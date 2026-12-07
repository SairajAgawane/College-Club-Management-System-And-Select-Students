import os
import functools
import re
import secrets
import tempfile
from datetime import datetime, timedelta
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, abort, send_from_directory
from werkzeug.security import generate_password_hash, check_password_hash
from database.db import (
    get_db_connection,
    init_db,
    ensure_db_initialized,
    resolve_application_approver,
    ensure_club_authorities,
    sync_and_merge_technical_coding_authorities,
    get_authority_clubs,
    get_authority_club_ids,
    normalize_authority_role,
)

IS_VERCEL = bool(os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'))

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'vit_club_hub_secret_2026_persistent_key')
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=8)


def get_upload_dir(subdir):
    """Return writable upload directory for subdir (uses temp uploads dir on Vercel read-only FS)."""
    tmp_base = os.path.join(tempfile.gettempdir(), 'uploads', subdir)
    if IS_VERCEL:
        os.makedirs(tmp_base, exist_ok=True)
        return tmp_base
    target = os.path.join(app.root_path, 'static', 'uploads', subdir)
    try:
        os.makedirs(target, exist_ok=True)
        return target
    except OSError:
        os.makedirs(tmp_base, exist_ok=True)
        return tmp_base


def resolve_upload_abs_path(rel_path):
    """Resolve a stored 'static/uploads/...' path to an existing file on disk or temp uploads."""
    rel = (rel_path or '').lstrip('/')
    if rel.startswith('static/uploads/'):
        sub = rel[len('static/uploads/'):]
        tmp_candidate = os.path.join(tempfile.gettempdir(), 'uploads', sub)
        if os.path.exists(tmp_candidate):
            return tmp_candidate
    return os.path.join(app.root_path, rel)


app.config['UPLOAD_FOLDER'] = get_upload_dir('resumes')
app.config['RESUME_UPLOAD_FOLDER'] = app.config['UPLOAD_FOLDER']


def generate_csrf_token():
    if '_csrf_token' not in session:
        session['_csrf_token'] = secrets.token_hex(24)
    return session['_csrf_token']


def verify_csrf_token():
    token = session.get('_csrf_token')
    form_token = request.form.get('csrf_token')
    if not token or not form_token or not secrets.compare_digest(str(token), str(form_token)):
        return False
    return True


# Context processor to inject user state into every template
@app.context_processor
def inject_user_context():
    upcoming_interviews_count = 0
    if 'student_id' in session:
        try:
            conn = get_db_connection()
            upcoming_interviews_count = conn.execute(
                "SELECT COUNT(*) as cnt FROM volunteer_applications WHERE student_id = ? AND status = 'Interview Scheduled'",
                (session['student_id'],)
            ).fetchone()['cnt']
            conn.close()
        except Exception:
            upcoming_interviews_count = 0
    return {
        'student_logged_in': 'student_id' in session,
        'student_name': session.get('student_name'),
        'student_id': session.get('student_id'),
        'student_email': session.get('student_email'),
        'admin_logged_in': 'admin_id' in session,
        'admin_name': session.get('admin_name'),
        'upcoming_interviews_count': upcoming_interviews_count,
        'csrf_token': generate_csrf_token
    }

# Decorators for role-based access control (RBAC)
def student_required(view):
    @functools.wraps(view)
    def wrapped_view(**kwargs):
        # Prevent admin or unauthenticated users from accessing student portal
        if 'student_id' not in session:
            if 'admin_id' in session:
                flash("Admin cannot access student-only features. Please sign in as a student.", "warning")
            else:
                flash("Please sign in or register to access student services and dashboards.", "info")
            return redirect(url_for('login', next=request.url))
        return view(**kwargs)
    return wrapped_view

def dict_from_row(row):
    """Converts a sqlite3.Row object to a dict."""
    return dict(row) if row else {}

def save_uploaded_file(file_storage, subdir, prefix):
    """Safely save uploaded image or resume under static/uploads/<subdir>/ and return relative static path."""
    if not file_storage or not getattr(file_storage, 'filename', ''):
        return None
    from werkzeug.utils import secure_filename
    raw_name = secure_filename(file_storage.filename)
    if '.' not in raw_name:
        return None
    ext = raw_name.rsplit('.', 1)[1].lower()
    allowed = {'png', 'jpg', 'jpeg', 'webp', 'pdf', 'doc', 'docx'}
    if ext not in allowed:
        return None
    file_storage.stream.seek(0, os.SEEK_END)
    size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if size <= 0 or size > 5 * 1024 * 1024:
        return None
    unique_name = f"{prefix}_{int(datetime.now().timestamp())}_{raw_name}"
    upload_dir = get_upload_dir(subdir)
    file_storage.save(os.path.join(upload_dir, unique_name))
    return f"static/uploads/{subdir}/{unique_name}"


def validate_and_save_resume(file_storage, prefix, max_bytes=5 * 1024 * 1024):
    """Validate PDF/DOC/DOCX type & size (<=5MB) and store resume securely. Returns (rel_path, error_msg)."""
    if not file_storage or not getattr(file_storage, 'filename', '').strip():
        return None, "Please choose a resume file (PDF, DOC, or DOCX) to upload."
    from werkzeug.utils import secure_filename
    raw_name = secure_filename(file_storage.filename)
    if '.' not in raw_name:
        return None, "Invalid filename. Please upload a PDF, DOC, or DOCX file."
    ext = raw_name.rsplit('.', 1)[1].lower()
    if ext not in {'pdf', 'doc', 'docx'}:
        return None, "Unsupported file format. Only PDF, DOC, and DOCX files are allowed."
    file_storage.stream.seek(0, os.SEEK_END)
    size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if size <= 0:
        return None, "Uploaded resume file is empty."
    if size > max_bytes:
        return None, f"File size exceeds 5 MB limit ({size / (1024 * 1024):.1f} MB)."
    unique_name = f"{prefix}_{int(datetime.now().timestamp())}_{raw_name}"
    upload_dir = get_upload_dir('resumes')
    file_storage.save(os.path.join(upload_dir, unique_name))
    return f"static/uploads/resumes/{unique_name}", None


def generate_whatsapp_qr(club_id, whatsapp_link):
    """Generate a real PNG QR code for a club's WhatsApp invite link using Python qrcode."""
    if not whatsapp_link:
        return None
    import qrcode
    qr = qrcode.QRCode(version=1, box_size=8, border=2)
    qr.add_data(whatsapp_link)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0F172A", back_color="#FFFFFF")
    qr_dir = get_upload_dir('qr_codes')
    filename = f"club_{club_id}_whatsapp_qr.png"
    img.save(os.path.join(qr_dir, filename))
    return f"static/uploads/qr_codes/{filename}"


def format_wa_phone(phone_raw):
    """Return normalized digits for https://wa.me/COUNTRYCODEPHONENUMBER (defaults 91 for 10-digit Indian mobile)."""
    digits = re.sub(r'\D', '', str(phone_raw or ''))
    if not digits:
        return ''
    if len(digits) == 10:
        return '91' + digits
    return digits

POSITION_BY_YEAR = {
    'First Year': 'Volunteer',
    'Second Year': 'Coordinator',
    'Third Year': 'Secretary',
    'Fourth Year': 'President',
}

YEAR_BY_POSITION = {
    'Volunteer': 'First Year',
    'Coordinator': 'Second Year',
    'Secretary': 'Third Year',
    'President': 'Fourth Year',
}

AUTHORITY_BY_POSITION = {
    'Volunteer': 'Coordinator',
    'Coordinator': 'Secretary',
    'Secretary': 'President',
    'President': 'Faculty Admin',
}

MESSAGE_PERMISSIONS = {
    'Faculty Admin': ['Club President', 'President', 'Club Secretary', 'Secretary', 'Club Coordinator', 'Coordinator'],
    'Club President': ['Faculty Admin', 'Club Secretary', 'Secretary', 'Club Coordinator', 'Coordinator', 'Student'],
    'President': ['Faculty Admin', 'Club Secretary', 'Secretary', 'Club Coordinator', 'Coordinator', 'Student'],
    'Club Secretary': ['Faculty Admin', 'Club President', 'President', 'Club Coordinator', 'Coordinator', 'Student'],
    'Secretary': ['Faculty Admin', 'Club President', 'President', 'Club Coordinator', 'Coordinator', 'Student'],
    'Club Coordinator': ['Club Secretary', 'Secretary', 'Club President', 'President', 'Student'],
    'Coordinator': ['Club Secretary', 'Secretary', 'Club President', 'President', 'Student'],
    'Student': ['Club Coordinator', 'Coordinator', 'Club Secretary', 'Secretary', 'Club President', 'President'],
}


def normalize_academic_year(year_str):
    y = str(year_str or '').strip().lower()
    if 'first' in y or 'fy' in y or y == '1':
        return 'First Year'
    if 'second' in y or 'sy' in y or y == '2':
        return 'Second Year'
    if 'third' in y or 'ty' in y or y == '3':
        return 'Third Year'
    if 'fourth' in y or 'final' in y or 'btech' in y or y == '4':
        return 'Fourth Year'
    return 'First Year'


def get_eligible_position_for_year(year_str):
    return POSITION_BY_YEAR.get(normalize_academic_year(year_str), 'Volunteer')


def can_send_message(sender_role, receiver_role):
    allowed = MESSAGE_PERMISSIONS.get(sender_role, [])
    return receiver_role in allowed


def is_self_application(approver_admin, student_row):
    """Prevent any user from approving or reviewing their own student application."""
    if not approver_admin or not student_row:
        return False
    if approver_admin['student_id'] and approver_admin['student_id'] == student_row['id']:
        return True
    a_email = (approver_admin['email'] or '').strip().lower()
    s_email = (student_row['email'] or '').strip().lower()
    return bool(a_email and s_email and a_email == s_email)


def parse_club_filter(assigned_clubs):
    """Parse ?club_id=all|<id> against an authority's assigned clubs.
    Returns (selected_filter_str, scoped_club_ids, selected_club_or_None).
    """
    assigned_ids = [c['id'] for c in assigned_clubs]
    raw = request.args.get('club_id', 'all').strip()
    if raw and raw.lower() != 'all':
        try:
            cid = int(raw)
            if cid in assigned_ids:
                sel = next((c for c in assigned_clubs if c['id'] == cid), None)
                return str(cid), [cid], sel
        except ValueError:
            pass
    return 'all', assigned_ids, (assigned_clubs[0] if len(assigned_clubs) == 1 else None)


def format_club_scope_label(assigned_clubs, filtered_club=None):
    """Readable club label for sidebars and headers when an authority manages multiple clubs."""
    if filtered_club:
        return filtered_club['name']
    if not assigned_clubs:
        return 'Assigned Club'
    if len(assigned_clubs) == 1:
        return assigned_clubs[0]['name']
    return " & ".join(c['name'] for c in assigned_clubs)


def resolve_club_leadership(conn, club_row):
    """Resolve real non-empty President, Secretary, and Coordinator names using many-to-many club assignments."""
    cid = club_row['id']
    pres_row = conn.execute("""
        SELECT a.id, a.full_name, a.email, a.phone FROM admins a
        LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'President'
        WHERE a.status = 'Active' AND a.role IN ('Club President', 'President')
          AND (aca.id IS NOT NULL OR a.assigned_club_id = ?)
        ORDER BY CASE WHEN aca.id IS NOT NULL THEN 0 ELSE 1 END, a.id ASC LIMIT 1
    """, (cid, cid)).fetchone()
    sec_row = conn.execute("""
        SELECT a.id, a.full_name, a.email, a.phone FROM admins a
        LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'Secretary'
        WHERE a.status = 'Active' AND a.role IN ('Club Secretary', 'Secretary')
          AND (aca.id IS NOT NULL OR a.assigned_club_id = ? OR a.id = ? OR a.id IN (
              SELECT secretary_id FROM secretary_club_assignments WHERE club_id = ?
          ))
        ORDER BY CASE WHEN aca.id IS NOT NULL THEN 0 ELSE 1 END, a.id ASC LIMIT 1
    """, (cid, cid, club_row['secretary_id'], cid)).fetchone()
    coord_rows = conn.execute("""
        SELECT DISTINCT a.id, a.full_name, a.email, a.phone FROM admins a
        LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'Coordinator'
        WHERE a.status = 'Active' AND a.role IN ('Club Coordinator', 'Coordinator')
          AND (aca.id IS NOT NULL OR a.assigned_club_id = ?)
        ORDER BY a.id ASC
    """, (cid, cid)).fetchall()

    president_name = pres_row['full_name'] if pres_row and pres_row['full_name'] else (club_row['student_coordinator'] or club_row['faculty_coordinator'] or 'Pending Assignment')
    secretary_name = sec_row['full_name'] if sec_row and sec_row['full_name'] else 'Pending Assignment'
    coordinator_names = ", ".join(r['full_name'] for r in coord_rows if r['full_name']) if coord_rows else (club_row['faculty_coordinator'] or 'Pending Assignment')
    return {
        'president': pres_row,
        'president_name': president_name,
        'secretary': sec_row,
        'secretary_name': secretary_name,
        'coordinators': coord_rows,
        'coordinator_names': coordinator_names,
    }


def get_any_current_admin():
    """Return active admin row for Faculty Admin, President, Secretary, or Coordinator."""
    admin_id = session.get('admin_id')
    if not admin_id:
        return None
    conn = get_db_connection()
    admin = conn.execute("SELECT * FROM admins WHERE id = ? AND status = 'Active'", (admin_id,)).fetchone()
    conn.close()
    return admin


def promote_student_to_role(conn, student_row, club_id, target_role, approver_admin):
    """Promote an accepted student into Coordinator / Secretary / President in admins & leadership_appointments."""
    role_prefix = {'Club Coordinator': 'coord', 'Club Secretary': 'sec', 'Club President': 'pres'}.get(target_role, 'lead')
    clean_roll = re.sub(r'[^a-z0-9]', '', (student_row['roll_no'] or str(student_row['id'])).lower())[:10]
    uname = f"{role_prefix}_{clean_roll}_c{club_id}"
    club_row = conn.execute("SELECT name FROM clubs WHERE id = ?", (club_id,)).fetchone()
    club_name = club_row['name'] if club_row else f"Club {club_id}"

    existing = conn.execute(
        "SELECT * FROM admins WHERE LOWER(email) = LOWER(?) AND role = ?",
        (student_row['email'], target_role)
    ).fetchone()
    if existing:
        conn.execute("""
            UPDATE admins SET assigned_club_id = ?, status = 'Active', password = ?,
                   full_name = ?, student_id = ?, department = ?, academic_year = ?, roll_no = ?,
                   appointed_by = ?, appointed_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (club_id, student_row['password'], student_row['name'], student_row['id'],
              student_row['department'], normalize_academic_year(student_row['year']),
              student_row['roll_no'], approver_admin['id'], existing['id']))
        new_admin_id = existing['id']
        uname = existing['username']
    else:
        while conn.execute("SELECT id FROM admins WHERE username = ?", (uname,)).fetchone():
            uname = f"{uname}_{student_row['id']}"
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO admins (
                username, password, full_name, email, role, assigned_club_id,
                appointed_by, status, student_id, phone, department, academic_year, roll_no,
                profile_picture, appointed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Active', ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """, (uname, student_row['password'], student_row['name'], student_row['email'],
              target_role, club_id, approver_admin['id'], student_row['id'], student_row['phone'],
              student_row['department'], normalize_academic_year(student_row['year']),
              student_row['roll_no'], student_row['profile_picture']))
        new_admin_id = cur.lastrowid

    conn.execute("""
        INSERT INTO leadership_appointments (
            club_id, admin_id, student_id, member_name, email, department, academic_year,
            roll_no, role, responsibility, appointed_by, status, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Active', ?)
    """, (club_id, new_admin_id, student_row['id'], student_row['name'], student_row['email'],
          student_row['department'], normalize_academic_year(student_row['year']),
          student_row['roll_no'], target_role, f"{target_role} for {club_name}",
          approver_admin['id'], f"Approved by {approver_admin['full_name']}"))

    if target_role == 'Club Secretary':
        conn.execute("INSERT OR IGNORE INTO secretary_club_assignments (secretary_id, club_id) VALUES (?, ?)", (new_admin_id, club_id))
        conn.execute("UPDATE clubs SET secretary_id = COALESCE(secretary_id, ?) WHERE id = ?", (new_admin_id, club_id))
    elif target_role == 'Club President':
        conn.execute("UPDATE clubs SET student_coordinator = ? WHERE id = ?", (student_row['name'], club_id))
    elif target_role == 'Club Coordinator':
        conn.execute("UPDATE club_volunteer_groups SET coordinator_id = COALESCE(coordinator_id, ?) WHERE club_id = ?", (new_admin_id, club_id))

    norm_target_role = normalize_authority_role(target_role)
    if norm_target_role in ('Coordinator', 'Secretary', 'President'):
        conn.execute("""
            INSERT OR IGNORE INTO authority_club_assignments (admin_id, club_id, role, is_primary)
            VALUES (?, ?, ?, 1)
        """, (new_admin_id, club_id, norm_target_role))

    return new_admin_id, uname



def admin_required(view):
    @functools.wraps(view)
    def wrapped_view(**kwargs):
        # Strict Faculty Admin check: students, presidents, secretaries, coordinators cannot access /admin/*
        if 'admin_id' not in session or session.get('admin_role') != 'Faculty Admin':
            flash("Access Denied: Requires Faculty Admin Super Administration privileges.", "danger")
            return redirect(url_for('unified_login', next=request.url))
        if request.method == 'POST' and not verify_csrf_token():
            flash("Security verification failed (CSRF token invalid or expired). Please retry.", "danger")
            return redirect(request.referrer or url_for('admin_dashboard'))
        return view(**kwargs)
    return wrapped_view

@app.template_filter('to_dict')
def to_dict_filter(row):
    return dict(row) if row else {}


# -------------------------------------------------------------
# PUBLIC ROUTES
# -------------------------------------------------------------

@app.route('/')
def home():
    return redirect(url_for('unified_login'))

@app.route('/classic_home')
def classic_home():
    conn = get_db_connection()
    # Fetch stats
    total_clubs = conn.execute("SELECT COUNT(*) as cnt FROM clubs").fetchone()['cnt']
    total_students = conn.execute("SELECT COUNT(*) as cnt FROM students").fetchone()['cnt']
    total_events = conn.execute("SELECT COUNT(*) as cnt FROM events WHERE status = 'Upcoming'").fetchone()['cnt']
    total_registrations = conn.execute("SELECT COUNT(*) as cnt FROM club_registrations").fetchone()['cnt']

    # Fetch featured clubs (e.g. top 6)
    featured_clubs = conn.execute("SELECT * FROM clubs ORDER BY id ASC LIMIT 6").fetchall()
    
    # Fetch upcoming events (top 3)
    upcoming_events = conn.execute('''
        SELECT e.*, c.name as club_name, c.icon as club_icon
        FROM events e
        JOIN clubs c ON e.club_id = c.id
        WHERE e.status = 'Upcoming'
        ORDER BY e.date ASC
        LIMIT 3
    ''').fetchall()

    conn.close()
    return render_template('index.html',
                           stats={
                               'clubs': total_clubs,
                               'students': total_students,
                               'events': total_events,
                               'registrations': total_registrations
                           },
                           featured_clubs=featured_clubs,
                           upcoming_events=upcoming_events)


@app.route('/clubs')
def clubs():
    category = request.args.get('category', 'all')
    search = request.args.get('q', '').strip()

    conn = get_db_connection()
    query = "SELECT c.*, (SELECT COUNT(*) FROM club_registrations WHERE club_id = c.id AND status = 'Approved') as member_count FROM clubs c WHERE 1=1"
    params = []

    if search:
        query += " AND (c.name LIKE ? OR c.description LIKE ? OR c.faculty_coordinator LIKE ? OR c.student_coordinator LIKE ?)"
        wildcard = f"%{search}%"
        params.extend([wildcard, wildcard, wildcard, wildcard])

    if category and category != 'all':
        query += " AND c.category LIKE ?"
        params.append(f"%{category}%")

    query += " ORDER BY c.id ASC"
    club_list = conn.execute(query, params).fetchall()

    # Get student's registered club IDs if logged in
    joined_club_ids = set()
    if 'student_id' in session:
        registered = conn.execute(
            "SELECT club_id FROM club_registrations WHERE student_id = ?",
            (session['student_id'],)
        ).fetchall()
        joined_club_ids = {r['club_id'] for r in registered}

    conn.close()
    return render_template('clubs.html', clubs=club_list, joined_club_ids=joined_club_ids, search=search, selected_category=category)


@app.route('/clubs/<int:club_id>')
def club_details(club_id):
    conn = get_db_connection()
    club = conn.execute("SELECT * FROM clubs WHERE id = ?", (club_id,)).fetchone()
    if not club:
        conn.close()
        flash("Requested club not found.", "danger")
        return redirect(url_for('clubs'))

    # Members count
    members_count = conn.execute(
        "SELECT COUNT(*) as count FROM club_registrations WHERE club_id = ? AND status = 'Approved'",
        (club_id,)
    ).fetchone()['count']

    # Club events
    club_events = conn.execute(
        "SELECT * FROM events WHERE club_id = ? ORDER BY date ASC",
        (club_id,)
    ).fetchall()

    # Check if logged in user is member or applicant
    user_status = None
    user_application = None
    if 'student_id' in session:
        membership = conn.execute(
            "SELECT * FROM club_registrations WHERE student_id = ? AND club_id = ?",
            (session['student_id'], club_id)
        ).fetchone()
        if membership:
            user_status = membership['status']
            user_application = dict(membership)

    conn.close()
    return render_template('club_details.html', club=club, members_count=members_count, events=club_events, user_status=user_status, user_application=user_application)


@app.route('/events')
def events():
    search = request.args.get('q', '').strip()
    conn = get_db_connection()
    query = '''
        SELECT e.*, c.name as club_name, c.icon as club_icon,
               (SELECT COUNT(*) FROM event_registrations WHERE event_id = e.id) as registered_count
        FROM events e
        JOIN clubs c ON e.club_id = c.id
        WHERE 1=1
    '''
    params = []
    if search:
        query += " AND (e.title LIKE ? OR e.venue LIKE ? OR c.name LIKE ?)"
        wildcard = f"%{search}%"
        params.extend([wildcard, wildcard, wildcard])

    query += " ORDER BY e.date ASC"
    event_list = conn.execute(query, params).fetchall()

    registered_event_ids = set()
    if 'student_id' in session:
        reg_events = conn.execute(
            "SELECT event_id FROM event_registrations WHERE student_id = ?",
            (session['student_id'],)
        ).fetchall()
        registered_event_ids = {r['event_id'] for r in reg_events}

    conn.close()
    return render_template('events.html', events=event_list, registered_event_ids=registered_event_ids, search=search)


# -------------------------------------------------------------
# STUDENT AUTH & REGISTRATION
# -------------------------------------------------------------

@app.route('/register', methods=['GET', 'POST'])
def register():
    """Public Student Registration: Creates student account with automatic 'Student' role."""
    conn = get_db_connection()
    all_clubs = conn.execute("SELECT id, name FROM clubs ORDER BY name ASC").fetchall()
    preselected_club = request.args.get('club_id', type=int)

    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '').strip()
        confirm_password = request.form.get('confirm_password', '').strip()
        roll_no = request.form.get('roll_no', '').strip().upper()
        department = request.form.get('department', '').strip()
        year = normalize_academic_year(request.form.get('year', '').strip())
        division = request.form.get('division', 'A').strip() or 'A'
        phone = request.form.get('phone', '').strip()
        selected_club_id = request.form.get('club_id', type=int)

        if not (name and email and password and roll_no and department and year and phone):
            flash("All fields marked with an asterisk are required.", "warning")
            conn.close()
            return render_template('register.html', clubs=all_clubs, preselected_club=preselected_club)

        # Email format validation
        import re
        if not re.match(r"[^@]+@[^@]+\.[^@]+", email):
            flash("Please enter a valid college email address.", "warning")
            conn.close()
            return render_template('register.html', clubs=all_clubs, preselected_club=preselected_club)

        # Confirm password matching
        if confirm_password and password != confirm_password:
            flash("Passwords do not match. Please re-enter your password.", "warning")
            conn.close()
            return render_template('register.html', clubs=all_clubs, preselected_club=preselected_club)

        if len(password) < 6:
            flash("Password must be at least 6 characters long.", "warning")
            conn.close()
            return render_template('register.html', clubs=all_clubs, preselected_club=preselected_club)

        # Check existing email / roll_no in students or admins
        existing = conn.execute(
            "SELECT id, email, roll_no FROM students WHERE email = ? OR roll_no = ?",
            (email, roll_no)
        ).fetchone()

        if existing:
            if existing['email'] == email:
                flash("An account with this Email already exists. Please log in.", "danger")
            else:
                flash("A student with this PRN / Roll Number is already registered.", "danger")
            conn.close()
            return render_template('register.html', clubs=all_clubs, preselected_club=preselected_club)

        # Profile Picture handling (optional)
        profile_pic_file = request.files.get('profile_pic')
        pic_filename = None
        if profile_pic_file and profile_pic_file.filename:
            from werkzeug.utils import secure_filename
            pic_filename = secure_filename(f"avatar_{roll_no}_{profile_pic_file.filename}")
            upload_dir = get_upload_dir('avatars')
            profile_pic_file.save(os.path.join(upload_dir, pic_filename))
            pic_filename = f"static/uploads/avatars/{pic_filename}"

        # Create student with hashed password
        hashed = generate_password_hash(password)
        cursor = conn.cursor()
        resume_file = request.files.get('resume_file')
        reg_resume_path = save_uploaded_file(resume_file, 'resumes', f'reg_resume_{roll_no}')
        reg_resume_name = os.path.basename(reg_resume_path) if reg_resume_path else None
        cursor.execute('''
            INSERT INTO students (name, email, password, roll_no, prn_number, department, branch, year, division, phone, profile_picture, resume_url, resume_filename, account_status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Active')
        ''', (name, email, hashed, roll_no, roll_no, department, department, year, division, phone, pic_filename, reg_resume_path, reg_resume_name))
        conn.commit()
        student_id = cursor.lastrowid

        # Register into selected club if chosen and create properly routed Volunteer application
        if selected_club_id:
            club_row = conn.execute("SELECT id, name FROM clubs WHERE id = ?", (selected_club_id,)).fetchone()
            if club_row:
                cursor.execute('''
                    INSERT INTO club_registrations (student_id, club_id, status)
                    VALUES (?, ?, 'Submitted')
                ''', (student_id, selected_club_id))
                approver_id, authority_role = resolve_application_approver(conn, selected_club_id, 'Volunteer', None)
                cursor.execute("""
                    INSERT INTO volunteer_applications (
                        student_id, club_id, position_id, coordinator_id, assigned_approver_id,
                        status, applied_position, approving_authority_role, student_year_normalized,
                        preferred_position, academic_year, department, prn_number, roll_number,
                        branch, division, applicant_photo, resume_filename, resume_path,
                        skills, experience, why_join_club, additional_info, viewed_by_coordinator
                    ) VALUES (?, ?, NULL, ?, ?, 'Pending', 'Volunteer', ?, ?, 'Club Volunteer', ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', 'Joined during student registration', '', 0)
                """, (student_id, selected_club_id, approver_id, approver_id, authority_role, year,
                      year, department, roll_no, roll_no, department, division, pic_filename,
                      reg_resume_name, reg_resume_path))
                new_app_id = cursor.lastrowid
                app_code = f"APP-2026-{selected_club_id}-{new_app_id:04d}"
                conn.execute("UPDATE volunteer_applications SET application_code = ? WHERE id = ?", (app_code, new_app_id))
                student_row = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
                _route_new_application_notifications(conn, student_row, selected_club_id, club_row['name'], 'Volunteer', app_code, authority_role, approver_id=approver_id, new_app_id=new_app_id)
                conn.commit()

        # Audit Log
        cursor.execute('''
            INSERT INTO audit_logs (actor_name, actor_role, action, details)
            VALUES (?, 'Student', 'Student Self-Registration', ?)
        ''', (name, f"New student {name} registered with PRN {roll_no} (Role: Student / Volunteer)"))
        conn.commit()

        # Log student into session automatically
        session.clear()
        session['student_id'] = student_id
        session['student_name'] = name
        session['student_email'] = email
        session['user_role'] = 'Student'
        conn.close()

        flash(f"Account created successfully! Welcome to ClubHub, {name}.", "success")
        return redirect(url_for('student_dashboard'))

    conn.close()
    return render_template('register.html', clubs=all_clubs, preselected_club=preselected_club)


@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'student_id' in session:
        return redirect(url_for('student_dashboard'))

    if request.method == 'POST':
        identifier = request.form.get('identifier', '').strip() # can be email or PRN
        password = request.form.get('password', '').strip()

        if not identifier or not password:
            flash("Please enter both email/roll number and password.", "warning")
            return render_template('login.html')

        conn = get_db_connection()
        # Find student by email or roll_no (case-insensitive)
        student = conn.execute(
            "SELECT * FROM students WHERE LOWER(email) = LOWER(?) OR UPPER(roll_no) = UPPER(?) OR UPPER(COALESCE(prn_number, '')) = UPPER(?)",
            (identifier, identifier, identifier)
        ).fetchone()
        conn.close()

        if student and check_password_hash(student['password'], password):
            # Clear entire prior session to prevent stale student/admin role collisions
            session.clear()
            session.permanent = True
            session['student_id'] = student['id']
            session['student_name'] = student['name']
            session['student_email'] = student['email']
            session['user_role'] = 'Student'
            flash(f"Welcome back, {student['name']}!", "success")
            next_page = request.args.get('next')
            return redirect(next_page or url_for('student_dashboard'))
        else:
            flash("Invalid credentials. Please verify your Email/PRN and Password.", "danger")

    return render_template('login.html')


@app.route('/logout')
def logout():
    session.clear()
    flash("You have successfully logged out.", "info")
    return redirect(url_for('home'))


# -------------------------------------------------------------
# STUDENT ACTIONS & DASHBOARD
# -------------------------------------------------------------

@app.route('/student/legacy-dashboard')
@student_required
def legacy_student_dashboard():
    student_id = session['student_id']
    conn = get_db_connection()

    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()

    # Joined clubs & Application pipeline
    joined_clubs = conn.execute('''
        SELECT c.*, cr.status as reg_status, cr.registered_at as join_date, cr.id as reg_id,
               cr.skills, cr.interests, cr.reason, cr.interview_date, cr.interview_time, cr.interview_venue, cr.interview_notes
        FROM club_registrations cr
        JOIN clubs c ON cr.club_id = c.id
        WHERE cr.student_id = ?
        ORDER BY cr.registered_at DESC
    ''', (student_id,)).fetchall()

    # Registered events
    registered_events = conn.execute('''
        SELECT e.*, c.name as club_name, er.registered_at as event_reg_date
        FROM event_registrations er
        JOIN events e ON er.event_id = e.id
        JOIN clubs c ON e.club_id = c.id
        WHERE er.student_id = ?
        ORDER BY e.date ASC
    ''', (student_id,)).fetchall()

    # Available clubs they haven't joined yet
    joined_ids = [c['id'] for c in joined_clubs]
    if joined_ids:
        placeholders = ','.join(['?'] * len(joined_ids))
        available_clubs = conn.execute(
            f"SELECT * FROM clubs WHERE id NOT IN ({placeholders}) LIMIT 4", joined_ids
        ).fetchall()
    else:
        available_clubs = conn.execute("SELECT * FROM clubs LIMIT 4").fetchall()

    # Upcoming events they haven't registered for
    reg_event_ids = [e['id'] for e in registered_events]
    if reg_event_ids:
        placeholders = ','.join(['?'] * len(reg_event_ids))
        available_events = conn.execute(
            f"SELECT e.*, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id WHERE e.id NOT IN ({placeholders}) AND e.status = 'Upcoming' ORDER BY e.date ASC LIMIT 3", reg_event_ids
        ).fetchall()
    else:
        available_events = conn.execute(
            "SELECT e.*, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id WHERE e.status = 'Upcoming' ORDER BY e.date ASC LIMIT 3"
        ).fetchall()

    conn.close()
    return render_template('student_dashboard.html',
                           student=student,
                           joined_clubs=joined_clubs,
                           registered_events=registered_events,
                           available_clubs=available_clubs,
                           available_events=available_events)


@app.route('/clubs/<int:club_id>/join', methods=['POST'])
@student_required
def join_club(club_id):
    student_id = session['student_id']
    conn = get_db_connection()

    club = conn.execute("SELECT * FROM clubs WHERE id = ?", (club_id,)).fetchone()
    if not club:
        conn.close()
        flash("Club does not exist.", "danger")
        return redirect(url_for('clubs'))

    # Retrieve application form fields
    interests = request.form.get('interests', '').strip()
    skills = request.form.get('skills', '').strip()
    reason = request.form.get('reason', '').strip()
    past_experience = request.form.get('past_experience', '').strip()

    # Check if already registered or applied
    existing = conn.execute(
        "SELECT * FROM club_registrations WHERE student_id = ? AND club_id = ?",
        (student_id, club_id)
    ).fetchone()

    if existing:
        flash(f"You have already submitted an application for {club['name']} (Status: {existing['status']}).", "info")
    else:
        student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
        conn.execute('''
            INSERT INTO club_registrations (
                student_id, club_id, status, reason, skills, interests, past_experience, portfolio_url
            ) VALUES (?, ?, 'Submitted', ?, ?, ?, ?, ?)
        ''', (student_id, club_id, reason, skills, interests, past_experience, request.form.get('portfolio_url', '').strip()))

        # Ensure legacy club join also creates a strictly routed Volunteer application in unified workflow
        dup_va = conn.execute(
            "SELECT id FROM volunteer_applications WHERE student_id = ? AND club_id = ? AND COALESCE(applied_position, 'Volunteer') = 'Volunteer' AND status != 'Rejected'",
            (student_id, club_id)
        ).fetchone()
        if student and not dup_va:
            norm_year = normalize_academic_year(student['year'])
            approver_id, authority_role = resolve_application_approver(conn, club_id, 'Volunteer', None)
            resume_path = student['resume_url']
            resume_name = os.path.basename(resume_path) if resume_path else (student['resume_filename'] or '')
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO volunteer_applications (
                    student_id, club_id, position_id, coordinator_id, assigned_approver_id,
                    status, applied_position, approving_authority_role, student_year_normalized,
                    preferred_position, academic_year, department, prn_number, roll_number,
                    branch, division, applicant_photo, resume_filename, resume_path,
                    skills, experience, why_join_club, additional_info, viewed_by_coordinator
                ) VALUES (?, ?, NULL, ?, ?, 'Pending', 'Volunteer', ?, ?, 'Club Volunteer', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """, (student_id, club_id, approver_id, approver_id, authority_role, norm_year,
                  norm_year, student['department'], student['roll_no'], student['class_roll_no'],
                  student['branch'] or student['department'], student['division'], student['profile_picture'],
                  resume_name, resume_path, skills, past_experience or skills,
                  reason or 'Applying to join club as Volunteer', interests))
            new_app_id = cur.lastrowid
            app_code = f"APP-2026-{club_id}-{new_app_id:04d}"
            conn.execute("UPDATE volunteer_applications SET application_code = ? WHERE id = ?", (app_code, new_app_id))
            log_app_history(conn, new_app_id, 'Pending', f"Joined {club['name']} as Volunteer", 'Student', student_id)
            _route_new_application_notifications(conn, student, club_id, club['name'], 'Volunteer', app_code, authority_role, approver_id=approver_id, new_app_id=new_app_id)

        conn.commit()
        flash(f"Application submitted successfully for {club['name']} and forwarded to the Club Coordinator!", "success")

    conn.close()
    return redirect(request.referrer or url_for('club_details', club_id=club_id))


@app.route('/clubs/<int:club_id>/leave', methods=['POST'])
@student_required
def leave_club(club_id):
    student_id = session['student_id']
    conn = get_db_connection()
    conn.execute(
        "DELETE FROM club_registrations WHERE student_id = ? AND club_id = ?",
        (student_id, club_id)
    )
    conn.commit()
    conn.close()
    flash("You have left the club membership.", "warning")
    return redirect(url_for('student_dashboard'))


@app.route('/events/<int:event_id>/register', methods=['POST'])
@student_required
def register_event(event_id):
    student_id = session['student_id']
    conn = get_db_connection()

    event = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if not event:
        conn.close()
        flash("Event not found.", "danger")
        return redirect(url_for('events'))

    # Check capacity
    count = conn.execute("SELECT COUNT(*) as count FROM event_registrations WHERE event_id = ?", (event_id,)).fetchone()['count']
    if count >= event['capacity']:
        conn.close()
        flash(f"Sorry, {event['title']} has reached maximum capacity ({event['capacity']} seats).", "warning")
        return redirect(url_for('events'))

    # Check duplicate
    existing = conn.execute(
        "SELECT * FROM event_registrations WHERE student_id = ? AND event_id = ?",
        (student_id, event_id)
    ).fetchone()

    if existing:
        flash(f"You are already registered for {event['title']}.", "info")
    else:
        conn.execute(
            "INSERT INTO event_registrations (student_id, event_id, status) VALUES (?, ?, 'Confirmed')",
            (student_id, event_id)
        )
        conn.execute("""
            INSERT INTO notifications (student_id, title, message, type)
            VALUES (?, 'Event Registration Confirmed', ?, 'success')
        """, (student_id, f"Your registration for '{event['title']}' on {event['date']} has been confirmed!"))
        conn.commit()
        flash(f"You have successfully registered for {event['title']}! See you there.", "success")

    conn.close()
    return redirect(request.referrer or url_for('events'))


# -------------------------------------------------------------
# ADMIN AUTH & DASHBOARD
# -------------------------------------------------------------

@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if 'admin_id' in session:
        return redirect(url_for('admin_dashboard'))

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip()

        conn = get_db_connection()
        admin = conn.execute("SELECT * FROM admins WHERE username = ?", (username,)).fetchone()

        if admin and check_password_hash(admin['password'], password):
            if admin['status'] == 'Merged':
                conn.close()
                flash(
                    "Technical Club and Coding Club authority accounts have been merged into a single login per role "
                    "(Coordinator: coord_cc, Secretary: secretary_cc, President: president_cc). "
                    "Please sign in using the unified credentials for your role.",
                    "info"
                )
                return redirect(url_for('unified_login'))
            # Clear student session if exists to avoid role collision
            session.clear()
            session.permanent = True
            session['admin_id'] = admin['id']
            session['admin_name'] = admin['full_name']
            session['admin_username'] = admin['username']
            session['admin_role'] = admin['role']
            assigned_club_ids = get_authority_club_ids(conn, admin)
            session['assigned_club_id'] = assigned_club_ids[0] if assigned_club_ids else admin['assigned_club_id']
            session['assigned_club_ids'] = assigned_club_ids
            conn.execute("UPDATE admins SET last_login = CURRENT_TIMESTAMP WHERE id = ?", (admin['id'],))
            conn.commit()
            conn.close()
            
            flash(f"Access Granted: Welcome {admin['full_name']} ({admin['role']}).", "success")
            if admin['role'] == 'Faculty Admin':
                return redirect(url_for('admin_dashboard'))
            elif admin['role'] == 'Club President':
                return redirect(url_for('president_dashboard'))
            elif admin['role'] == 'Club Secretary':
                return redirect(url_for('secretary_dashboard'))
            elif admin['role'] in ['Club Coordinator', 'Coordinator']:
                return redirect(url_for('coordinator_dashboard'))
            return redirect(url_for('admin_dashboard'))
        else:
            conn.close()
            flash("Invalid administrator credentials. Access denied.", "danger")

    return render_template('admin/login.html')


@app.route('/admin/logout')
def admin_logout():
    session.clear()
    flash("Logged out successfully.", "info")
    return redirect(url_for('unified_login'))


@app.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    return faculty_admin_dashboard()


# -------------------------------------------------------------
# ADMIN CRUD: CLUBS
# -------------------------------------------------------------

@app.route('/admin/clubs/add', methods=['POST'])
@admin_required
def admin_add_club():
    name = request.form.get('name', '').strip()
    category = request.form.get('category', '').strip()
    description = request.form.get('description', '').strip()
    faculty_coordinator = request.form.get('faculty_coordinator', '').strip()
    faculty_phone = request.form.get('faculty_phone', '').strip()
    student_coordinator = request.form.get('student_coordinator', '').strip()
    student_phone = request.form.get('student_phone', '').strip()
    email = request.form.get('email', '').strip()
    meeting_schedule = request.form.get('meeting_schedule', '').strip()
    icon = request.form.get('icon', 'fa-users').strip()
    image_url = request.form.get('image_url', '').strip()
    banner_gradient = request.form.get('banner_gradient', 'linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%)').strip()
    established_year = request.form.get('established_year', '2024').strip()

    if not (name and description and faculty_coordinator and student_coordinator):
        flash("Club Name, Description, Faculty Coordinator, and Student Coordinator are required.", "danger")
        return redirect(url_for('admin_dashboard') + '#clubs-section')

    if not image_url:
        image_url = "https://images.unsplash.com/photo-1522071820081-009f0129c71c?auto=format&fit=crop&w=800&q=80"

    conn = get_db_connection()
    try:
        conn.execute('''
            INSERT INTO clubs (name, category, description, faculty_coordinator, faculty_phone,
                              student_coordinator, student_phone, email, meeting_schedule,
                              icon, image_url, banner_gradient, established_year)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (name, category, description, faculty_coordinator, faculty_phone,
              student_coordinator, student_phone, email, meeting_schedule,
              icon, image_url, banner_gradient, established_year))
        conn.commit()
        ensure_club_authorities(conn)
        flash(f"Club '{name}' created successfully!", "success")
    except Exception as e:
        flash(f"Error creating club: {e}", "danger")
    finally:
        conn.close()

    return redirect(url_for('admin_dashboard') + '#clubs-section')


@app.route('/admin/clubs/<int:club_id>/edit', methods=['POST'])
@admin_required
def admin_edit_club(club_id):
    name = request.form.get('name', '').strip()
    category = request.form.get('category', '').strip()
    description = request.form.get('description', '').strip()
    faculty_coordinator = request.form.get('faculty_coordinator', '').strip()
    faculty_phone = request.form.get('faculty_phone', '').strip()
    student_coordinator = request.form.get('student_coordinator', '').strip()
    student_phone = request.form.get('student_phone', '').strip()
    email = request.form.get('email', '').strip()
    meeting_schedule = request.form.get('meeting_schedule', '').strip()
    meeting_location = request.form.get('meeting_location', '').strip()
    icon = request.form.get('icon', '').strip()
    image_url = request.form.get('image_url', '').strip()

    conn = get_db_connection()
    try:
        conn.execute('''
            UPDATE clubs SET
                name = COALESCE(NULLIF(?, ''), name),
                category = COALESCE(NULLIF(?, ''), category),
                description = COALESCE(NULLIF(?, ''), description),
                faculty_coordinator = COALESCE(NULLIF(?, ''), faculty_coordinator),
                faculty_phone = COALESCE(NULLIF(?, ''), faculty_phone),
                student_coordinator = COALESCE(NULLIF(?, ''), student_coordinator),
                student_phone = COALESCE(NULLIF(?, ''), student_phone),
                email = COALESCE(NULLIF(?, ''), email),
                meeting_schedule = COALESCE(NULLIF(?, ''), meeting_schedule),
                meeting_location = COALESCE(NULLIF(?, ''), meeting_location),
                icon = COALESCE(NULLIF(?, ''), icon),
                image_url = COALESCE(NULLIF(?, ''), image_url)
            WHERE id = ?
        ''', (name, category, description, faculty_coordinator, faculty_phone,
              student_coordinator, student_phone, email, meeting_schedule,
              meeting_location, icon, image_url, club_id))
        conn.execute("""
            INSERT INTO audit_logs (actor_name, actor_role, user_id, action, details, related_club_id)
            VALUES (?, 'Faculty Admin', ?, 'Club Edited', ?, ?)
        """, (session.get('admin_name', 'Faculty Admin'), session.get('admin_id'), f"Updated club details for '{name or club_id}'", club_id))
        conn.commit()
        flash(f"Club '{name or club_id}' updated successfully!", "success")
    except Exception as e:
        flash(f"Error updating club: {e}", "danger")
    finally:
        conn.close()

    return redirect(request.referrer or url_for('admin_clubs'))


@app.route('/admin/clubs/<int:club_id>/delete', methods=['POST'])
@admin_required
def admin_delete_club(club_id):
    conn = get_db_connection()
    club = conn.execute("SELECT name, verification_status FROM clubs WHERE id = ?", (club_id,)).fetchone()
    if club:
        # Preserve historical records: soft-archive instead of destroying relational history
        conn.execute("UPDATE clubs SET verification_status = 'Archived' WHERE id = ?", (club_id,))
        conn.execute("""
            INSERT INTO audit_logs (actor_name, actor_role, user_id, action, details, related_club_id, previous_value, new_value)
            VALUES (?, 'Faculty Admin', ?, 'Club Archived', ?, ?, ?, 'Archived')
        """, (session.get('admin_name', 'Faculty Admin'), session.get('admin_id'),
              f"Safely archived club '{club['name']}' while preserving historical records", club_id, club['verification_status']))
        conn.commit()
        flash(f"Club '{club['name']}' safely archived (historical records preserved).", "info")
    conn.close()
    return redirect(request.referrer or url_for('admin_clubs'))


# -------------------------------------------------------------
# ADMIN CRUD: EVENTS
# -------------------------------------------------------------

@app.route('/admin/events/add', methods=['POST'])
@admin_required
def admin_add_event():
    club_id = request.form.get('club_id', type=int)
    title = request.form.get('title', '').strip()
    date = request.form.get('date', '').strip()
    time = request.form.get('time', '').strip()
    venue = request.form.get('venue', '').strip()
    description = request.form.get('description', '').strip()
    speaker = request.form.get('speaker', '').strip()
    banner_icon = request.form.get('banner_icon', 'fa-calendar-star').strip()
    capacity = request.form.get('capacity', 100, type=int)

    if not (club_id and title and date and time and venue and description):
        flash("Please fill in all mandatory event fields.", "danger")
        return redirect(url_for('admin_dashboard') + '#events-section')

    conn = get_db_connection()
    try:
        conn.execute('''
            INSERT INTO events (club_id, title, date, time, venue, description, speaker, banner_icon, capacity)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (club_id, title, date, time, venue, description, speaker, banner_icon, capacity))
        conn.commit()
        flash(f"Event '{title}' scheduled successfully!", "success")
    except Exception as e:
        flash(f"Error scheduling event: {e}", "danger")
    finally:
        conn.close()

    return redirect(url_for('admin_dashboard') + '#events-section')


@app.route('/admin/events/<int:event_id>/edit', methods=['POST'])
@admin_required
def admin_edit_event(event_id):
    club_id = request.form.get('club_id', type=int)
    title = request.form.get('title', '').strip()
    date = request.form.get('date', '').strip()
    time = request.form.get('time', '').strip()
    venue = request.form.get('venue', '').strip()
    description = request.form.get('description', '').strip()
    speaker = request.form.get('speaker', '').strip()
    capacity = request.form.get('capacity', 100, type=int)
    status = request.form.get('status', 'Upcoming').strip()

    conn = get_db_connection()
    try:
        conn.execute('''
            UPDATE events SET
                club_id = ?, title = ?, date = ?, time = ?, venue = ?,
                description = ?, speaker = ?, capacity = ?, status = ?
            WHERE id = ?
        ''', (club_id, title, date, time, venue, description, speaker, capacity, status, event_id))
        conn.commit()
        flash(f"Event '{title}' updated successfully!", "success")
    except Exception as e:
        flash(f"Error updating event: {e}", "danger")
    finally:
        conn.close()

    return redirect(url_for('admin_dashboard') + '#events-section')


@app.route('/admin/events/<int:event_id>/delete', methods=['POST'])
@admin_required
def admin_delete_event(event_id):
    conn = get_db_connection()
    event = conn.execute("SELECT title FROM events WHERE id = ?", (event_id,)).fetchone()
    if event:
        conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
        conn.commit()
        flash(f"Event '{event['title']}' deleted successfully.", "success")
    conn.close()
    return redirect(url_for('admin_dashboard') + '#events-section')


# -------------------------------------------------------------
# ADMIN: REGISTRATION STATUS MANAGEMENT
# -------------------------------------------------------------

@app.route('/admin/registrations/<int:reg_id>/status', methods=['POST'])
@admin_required
def admin_update_registration_status(reg_id):
    new_status = request.form.get('status', 'Approved').strip()
    conn = get_db_connection()
    conn.execute("UPDATE club_registrations SET status = ? WHERE id = ?", (new_status, reg_id))
    conn.commit()
    conn.close()
    flash(f"Registration status updated to {new_status}.", "success")
    return redirect(url_for('admin_dashboard') + '#registrations-section')


@app.route('/admin/registrations/<int:reg_id>/delete', methods=['POST'])
@admin_required
def admin_delete_registration(reg_id):
    conn = get_db_connection()
    conn.execute("DELETE FROM club_registrations WHERE id = ?", (reg_id,))
    conn.commit()
    conn.close()
    flash("Club membership record removed.", "info")
    return redirect(url_for('admin_dashboard') + '#registrations-section')


@app.route('/admin/registrations/<int:reg_id>/schedule_interview', methods=['POST'])
@admin_required
def admin_schedule_interview(reg_id):
    interview_date = request.form.get('interview_date', '').strip()
    interview_time = request.form.get('interview_time', '').strip()
    interview_venue = request.form.get('interview_venue', '').strip()
    interview_notes = request.form.get('interview_notes', '').strip()

    conn = get_db_connection()
    conn.execute('''
        UPDATE club_registrations SET
            status = 'Interview Scheduled',
            interview_date = ?,
            interview_time = ?,
            interview_venue = ?,
            interview_notes = ?
        WHERE id = ?
    ''', (interview_date, interview_time, interview_venue, interview_notes, reg_id))
    conn.commit()
    conn.close()
    flash(f"Interview scheduled on {interview_date} at {interview_time} for student! Updated status to 'Interview Scheduled'.", "success")
    return redirect(url_for('admin_dashboard') + '#registrations-section')


# -------------------------------------------------------------
# INITIALIZE & RUN
# -------------------------------------------------------------


# =============================================================
# VIT PUNE ENHANCED MODULES & MASTER REQUIREMENTS
# =============================================================

# --- PART 1 & 2: VIT MAIN DESKTOP DASHBOARD ---
@app.route('/dashboard')
def dashboard():
    """Universal Role-Based Dashboard Entry. Directs students to student dashboard, and admins to their respective dashboards."""
    admin_role = session.get('admin_role')
    if admin_role == 'Faculty Admin':
        return redirect(url_for('admin_dashboard'))
    elif admin_role == 'Club President':
        return redirect(url_for('president_dashboard'))
    elif admin_role == 'Club Secretary':
        return redirect(url_for('secretary_dashboard'))
    elif admin_role in ['Club Coordinator', 'Coordinator']:
        return redirect(url_for('coordinator_dashboard'))

    # If student is logged in, redirect directly to student volunteer dashboard
    if 'student_id' in session:
        return redirect(url_for('student_dashboard'))

    # If nobody logged in, redirect to unified-login
    return redirect(url_for('unified_login'))


@app.route('/portal-overview')
def vit_dashboard():
    """VIT Pune Desktop-first Unified Master Overview."""
    conn = get_db_connection()
    user_name = session.get('student_name') or session.get('admin_name') or 'Visitor'
    user_id = session.get('student_id')

    # Summary Metrics from real database values
    total_clubs = conn.execute("SELECT COUNT(*) as cnt FROM clubs").fetchone()['cnt']
    total_students = conn.execute("SELECT COUNT(*) as cnt FROM students").fetchone()['cnt']
    total_applications = conn.execute("SELECT COUNT(*) as cnt FROM club_registrations").fetchone()['cnt']
    selected_students = conn.execute("SELECT COUNT(*) as cnt FROM club_registrations WHERE status IN ('Selected', 'Approved')").fetchone()['cnt']

    # Analytics: Club-wise Applications
    club_apps = conn.execute("""
        SELECT c.name, COUNT(r.id) as app_count
        FROM clubs c
        LEFT JOIN club_registrations r ON c.id = r.club_id
        GROUP BY c.id
        ORDER BY app_count DESC
        LIMIT 6
    """).fetchall()

    # Analytics: Application Status Distribution
    status_dist = conn.execute("""
        SELECT status, COUNT(*) as count
        FROM club_registrations
        GROUP BY status
    """).fetchall()

    # Upcoming Events with real database values
    upcoming_events = conn.execute("""
        SELECT e.*, c.name as club_name, c.icon as club_icon
        FROM events e
        JOIN clubs c ON e.club_id = c.id
        WHERE e.status = 'Upcoming'
        ORDER BY e.date ASC
        LIMIT 4
    """).fetchall()

    # Recent Applications
    recent_apps = conn.execute("""
        SELECT r.id, s.name as student_name, c.name as club_name, r.registered_at, r.status
        FROM club_registrations r
        JOIN students s ON r.student_id = s.id
        JOIN clubs c ON r.club_id = c.id
        ORDER BY r.registered_at DESC
        LIMIT 5
    """).fetchall()

    # Featured Clubs (Page 1 VIT requirement)
    featured_clubs = conn.execute("SELECT * FROM clubs ORDER BY id ASC LIMIT 6").fetchall()

    # Notifications count
    unread_notifs = 0
    if user_id:
        notif_row = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (user_id,)).fetchone()
        if notif_row:
            unread_notifs = notif_row['cnt']

    conn.close()
    return render_template('vit_dashboard.html',
                           user_name=user_name,
                           total_clubs=total_clubs,
                           total_students=total_students,
                           total_applications=total_applications,
                           selected_students=selected_students,
                           club_apps=club_apps,
                           status_dist=status_dist,
                           upcoming_events=upcoming_events,
                           recent_apps=recent_apps,
                           featured_clubs=featured_clubs,
                           unread_notifs=unread_notifs)


# --- PART 2: STUDENT MY APPLICATIONS & PROFILE ---
@app.route('/student/applications')
def student_applications():
    student_id = session.get('student_id')
    if not student_id:
        flash('Please sign in to view your applications.', 'info')
        return redirect(url_for('unified_login', next=request.url))
    return redirect(url_for('my_applications_page'))


@app.route('/student/profile', methods=['GET', 'POST'])
@student_required
def student_profile():
    return redirect(url_for('my_profile_page'))


# --- LEGACY CLUB REGISTRATION EVALUATOR (Retained for membership approval) ---
@app.route('/coordinator/legacy-registrations')
def coordinator_legacy_registrations():
    if 'admin_id' not in session:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    admin_id = session['admin_id']
    admin = conn.execute("SELECT * FROM admins WHERE id = ?", (admin_id,)).fetchone()
    assigned_clubs = get_authority_clubs(conn, admin)
    club_ids = [c['id'] for c in assigned_clubs]
    clubs = assigned_clubs if assigned_clubs else conn.execute("SELECT * FROM clubs").fetchall()
    if club_ids:
        ph = ",".join("?" for _ in club_ids)
        applications = conn.execute(f"""
            SELECT r.*, s.name as student_name, s.roll_no, s.email, s.department, s.year, c.name as club_name
            FROM club_registrations r
            JOIN students s ON r.student_id = s.id
            JOIN clubs c ON r.club_id = c.id
            WHERE r.club_id IN ({ph})
            ORDER BY r.registered_at DESC
        """, club_ids).fetchall()
        events = conn.execute(f"SELECT * FROM events WHERE club_id IN ({ph})", club_ids).fetchall()
    else:
        applications = []
        events = []
    conn.close()
    return render_template('coordinator_dashboard.html', admin=admin, clubs=clubs, assigned_clubs=assigned_clubs,
                           club=assigned_clubs[0] if assigned_clubs else None,
                           club_scope_label=format_club_scope_label(assigned_clubs),
                           applications=applications, events=events)


@app.route('/coordinator/applications/<int:reg_id>/evaluate', methods=['POST'])
def coordinator_evaluate_application(reg_id):
    if 'admin_id' not in session:
        flash('Unauthorized.', 'danger')
        return redirect(url_for('admin_login'))

    test_score = request.form.get('test_score')
    interview_score = request.form.get('interview_score')
    status = request.form.get('status')
    remarks = request.form.get('coordinator_remarks')
    interview_date = request.form.get('interview_date')
    interview_time = request.form.get('interview_time')
    interview_venue = request.form.get('interview_venue')

    conn = get_db_connection()
    membership_number = None
    digital_activated = 0
    if status == 'Selected':
        reg = conn.execute("SELECT * FROM club_registrations WHERE id = ?", (reg_id,)).fetchone()
        membership_number = reg['membership_number'] or f"VIT-MEM-{reg['club_id']}-{reg_id:04d}"
        digital_activated = 1

    conn.execute("""
        UPDATE club_registrations SET
            test_score = COALESCE(?, test_score),
            interview_score = COALESCE(?, interview_score),
            status = COALESCE(?, status),
            coordinator_remarks = COALESCE(?, coordinator_remarks),
            interview_date = COALESCE(?, interview_date),
            interview_time = COALESCE(?, interview_time),
            interview_venue = COALESCE(?, interview_venue),
            membership_number = COALESCE(?, membership_number),
            digital_card_activated = COALESCE(?, digital_card_activated)
        WHERE id = ?
    """, (test_score, interview_score, status, remarks, interview_date, interview_time, interview_venue, membership_number, digital_activated, reg_id))

    reg_record = conn.execute("SELECT * FROM club_registrations WHERE id = ?", (reg_id,)).fetchone()
    if reg_record:
        conn.execute("""
            INSERT INTO notifications (student_id, title, message, type)
            VALUES (?, ?, ?, ?)
        """, (reg_record['student_id'], f"Status Update: {status}", f"Your application status has been updated to {status}.", 'info'))

    conn.commit()
    conn.close()
    flash(f'Application #{reg_id} evaluated and status updated to {status}.', 'success')
    return redirect(request.referrer or url_for('coordinator_dashboard'))


# --- PART 7: AI CLUB RECOMMENDATION MODULE ---
@app.route('/ai/recommendations')
def ai_recommendations():
    """Practical content-based filtering AI recommendation engine based on student skills, department & interests."""
    student_id = session.get('student_id')
    conn = get_db_connection()

    if student_id:
        student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    else:
        student = {
            'name': 'Aarav Sharma',
            'department': 'Computer Engineering',
            'year': 'Third Year',
            'skills': 'Python, C++, Machine Learning, Robotics, Algorithms',
            'interests': 'Artificial Intelligence, Competitive Coding, Research, Hackathons'
        }

    all_clubs = conn.execute("SELECT * FROM clubs").fetchall()
    
    student_str = f"{student['skills'] or ''} {student['interests'] or ''} {student['department'] or ''}".lower()
    student_tokens = set(re.findall(r'\w+', student_str))
    
    recommendations = []
    for c in all_clubs:
        club_corpus = f"{c['name']} {c['category']} {c['description']} {c['activities'] or ''} {c['skills_required'] or ''}".lower()
        club_tokens = set(re.findall(r'\w+', club_corpus))
        
        intersection = student_tokens.intersection(club_tokens)
        if club_tokens:
            base_score = len(intersection) / (len(student_tokens) + 1e-5)
            dept_bonus = 0.2 if student['department'].lower() in club_corpus else 0.0
            match_pct = min(98, max(45, int((base_score * 0.7 + dept_bonus * 0.3 + 0.35) * 100)))
        else:
            match_pct = 50

        matched_tags = list(intersection)[:4]
        reason = f"Strong alignment with skills: {', '.join(matched_tags)}" if matched_tags else f"Direct fit for {student['department']} students."

        recommendations.append({
            'club': c,
            'match_percentage': match_pct,
            'reason': reason
        })

    recommendations.sort(key=lambda x: x['match_percentage'], reverse=True)
    conn.close()

    return render_template('ai_recommendations.html', student=student, recommendations=recommendations[:8])


# --- PART 8: ANALYTICS & ADVANCED REPORTS MODULE ---
@app.route('/analytics')
def analytics_dashboard():
    conn = get_db_connection()
    
    total_apps = conn.execute("SELECT COUNT(*) as cnt FROM club_registrations").fetchone()['cnt']
    selected_apps = conn.execute("SELECT COUNT(*) as cnt FROM club_registrations WHERE status IN ('Selected', 'Approved')").fetchone()['cnt']
    rejected_apps = conn.execute("SELECT COUNT(*) as cnt FROM club_registrations WHERE status = 'Rejected'").fetchone()['cnt']
    shortlisted_apps = conn.execute("SELECT COUNT(*) as cnt FROM club_registrations WHERE status = 'Shortlisted'").fetchone()['cnt']
    pending_apps = conn.execute("SELECT COUNT(*) as cnt FROM club_registrations WHERE status IN ('Submitted', 'Draft', 'Under Review')").fetchone()['cnt']
    
    club_breakdown = conn.execute("""
        SELECT c.name, COUNT(r.id) as total_applications,
               SUM(CASE WHEN r.status IN ('Selected', 'Approved') THEN 1 ELSE 0 END) as selected_count
        FROM clubs c
        LEFT JOIN club_registrations r ON c.id = r.club_id
        GROUP BY c.id
        ORDER BY total_applications DESC
    """).fetchall()

    cat_breakdown = conn.execute("""
        SELECT category, COUNT(*) as club_count
        FROM clubs
        GROUP BY category
    """).fetchall()

    conn.close()
    return render_template('analytics_reports.html',
                           total_apps=total_apps,
                           selected_apps=selected_apps,
                           rejected_apps=rejected_apps,
                           shortlisted_apps=shortlisted_apps,
                           pending_apps=pending_apps,
                           club_breakdown=club_breakdown,
                           cat_breakdown=cat_breakdown)


# --- PART 9: IN-APP NOTIFICATIONS MODULE ---
@app.route('/notifications')
def view_notifications():
    if session.get('admin_role') in ['Club Coordinator', 'Coordinator']:
        return redirect(url_for('coordinator_notifications'))
    if session.get('admin_role') == 'Faculty Admin':
        return redirect(url_for('admin_notifications'))
    if session.get('admin_role') == 'Club President':
        return redirect(url_for('president_notifications'))
    if session.get('student_id'):
        return redirect(url_for('student_notifications_page'))
    return redirect(url_for('unified_login'))


# --- PART 10: DIGITAL CLUB ID GENERATOR ---
@app.route('/digital-id/<int:reg_id>')
def digital_club_id(reg_id):
    conn = get_db_connection()
    app_data = conn.execute("""
        SELECT r.*, s.name as student_name, s.roll_no, s.email, s.department, s.year,
               c.name as club_name, c.icon as club_icon, c.established_year, c.category as club_category
        FROM club_registrations r
        JOIN students s ON r.student_id = s.id
        JOIN clubs c ON r.club_id = c.id
        WHERE r.id = ?
    """, (reg_id,)).fetchone()
    conn.close()

    if not app_data:
        flash('Application record not found.', 'danger')
        return redirect(url_for('home'))

    return render_template('digital_id.html', member=app_data)


# =============================================================
# CLUB SECRETARY PORTAL (RECRUITMENT, APPLICATIONS, EVENTS & COMMUNICATION)
# =============================================================

def get_current_secretary():
    """Verify active Club Secretary and return (admin, assigned_clubs, active_club, unread_notif_count)."""
    if 'admin_id' not in session or session.get('admin_role') not in ['Club Secretary', 'Secretary']:
        return None, [], None, 0
    conn = get_db_connection()
    admin = conn.execute("SELECT * FROM admins WHERE id = ? AND status = 'Active'", (session['admin_id'],)).fetchone()
    if not admin or admin['role'] not in ['Club Secretary', 'Secretary']:
        conn.close()
        return None, [], None, 0

    assigned_rows = get_authority_clubs(conn, admin)
    active_club = assigned_rows[0] if assigned_rows else None
    unread_notifs = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    unread_msgs = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    conn.close()
    return admin, assigned_rows, active_club, unread_notifs + unread_msgs


def get_secretary_club_ids(assigned_clubs):
    return [c['id'] for c in assigned_clubs]


@app.route('/secretary/dashboard')
def secretary_dashboard():
    """Secretary Overview: Merged Multi-Club Coordinators, Volunteers, Requirements, Coordinator Apps & Club Filter."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_secretary()
    if not admin:
        flash("Access Denied: Requires active Club Secretary credentials.", "danger")
        return redirect(url_for('unified_login'))

    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()

    leaders = resolve_club_leadership(conn, filtered_club or active_club) if (filtered_club or active_club) else {'president_name': 'Pending Assignment', 'secretary_name': admin['full_name'], 'coordinator_names': 'Pending Assignment', 'coordinators': []}
    coordinators = conn.execute(f"""
        SELECT a.*,
               GROUP_CONCAT(c.name, ' & ') as club_name,
               (SELECT COUNT(*) FROM volunteer_applications va
                WHERE va.club_id IN ({ph}) AND COALESCE(va.applied_position, 'Volunteer') = 'Volunteer'
                  AND va.status IN ('Accepted', 'Selected')) as accepted_vols,
               (SELECT COUNT(*) FROM volunteer_duties vd WHERE vd.coordinator_id = a.id AND vd.club_id IN ({ph})) as assigned_duties,
               (SELECT la.responsibility FROM leadership_appointments la WHERE la.admin_id = a.id AND la.status = 'Active' ORDER BY la.id DESC LIMIT 1) as responsibility
        FROM admins a
        JOIN clubs c ON (c.id = a.assigned_club_id OR c.id IN (SELECT aca2.club_id FROM authority_club_assignments aca2 WHERE aca2.admin_id = a.id AND aca2.role = 'Coordinator'))
        WHERE c.id IN ({ph}) AND a.role IN ('Club Coordinator', 'Coordinator') AND a.status = 'Active'
        GROUP BY a.id
        ORDER BY a.full_name ASC
    """, scoped_ids + scoped_ids + scoped_ids).fetchall() if scoped_ids else []

    volunteers_team = conn.execute(f"""
        SELECT va.*, s.name as student_name, s.roll_no, s.department, s.year, c.name as club_name
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        WHERE va.club_id IN ({ph}) AND COALESCE(va.applied_position, 'Volunteer') = 'Volunteer' AND va.status IN ('Accepted', 'Selected')
        ORDER BY va.result_published_at DESC LIMIT 10
    """, scoped_ids).fetchall() if scoped_ids else []

    total_coordinators = len(coordinators)
    total_volunteers = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE club_id IN ({ph}) AND COALESCE(applied_position, 'Volunteer') = 'Volunteer' AND status IN ('Accepted', 'Selected')", scoped_ids).fetchone()['cnt'] if scoped_ids else 0
    active_requirements = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_positions WHERE club_id IN ({ph}) AND status = 'Open' AND COALESCE(approval_status, 'Approved') = 'Approved'", scoped_ids).fetchone()['cnt'] if scoped_ids else 0
    pending_req_approvals = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_positions WHERE club_id IN ({ph}) AND approval_status = 'Pending Approval' AND COALESCE(forwarded_to_role, '') = 'Club Secretary'", scoped_ids).fetchone()['cnt'] if scoped_ids else 0
    upcoming_events = conn.execute(f"SELECT e.*, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id WHERE e.club_id IN ({ph}) ORDER BY e.date DESC LIMIT 6", scoped_ids).fetchall() if scoped_ids else []
    pending_coord_apps = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE club_id IN ({ph}) AND COALESCE(NULLIF(TRIM(applied_position), ''), 'Volunteer') = 'Coordinator' AND status IN ('Submitted', 'Pending', 'Under Review') AND (assigned_approver_id = ? OR assigned_approver_id IS NULL)", scoped_ids + [admin['id']]).fetchone()['cnt'] if scoped_ids else 0
    accepted_coord_apps = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE club_id IN ({ph}) AND COALESCE(NULLIF(TRIM(applied_position), ''), 'Volunteer') = 'Coordinator' AND status IN ('Accepted', 'Shortlisted', 'Interview Scheduled', 'Selected')", scoped_ids).fetchone()['cnt'] if scoped_ids else 0
    rejected_coord_apps = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE club_id IN ({ph}) AND COALESCE(NULLIF(TRIM(applied_position), ''), 'Volunteer') = 'Coordinator' AND status = 'Rejected'", scoped_ids).fetchone()['cnt'] if scoped_ids else 0

    recent_coord_apps = conn.execute(f"""
        SELECT va.*, s.name as student_name, s.roll_no as student_code, c.name as club_name,
               COALESCE(vp.title, va.preferred_position, va.applied_position) as req_title
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') = 'Coordinator'
          AND (va.assigned_approver_id = ? OR va.assigned_approver_id IS NULL)
        ORDER BY CASE WHEN va.status IN ('Pending', 'Submitted', 'Under Review') THEN 0 ELSE 1 END, va.applied_at DESC
        LIMIT 8
    """, scoped_ids + [admin['id']]).fetchall() if scoped_ids else []

    pending_reqs_list = conn.execute(f"""
        SELECT vp.*, c.name as club_name, COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Coordinator') as creator_name
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.coordinator_id)
        WHERE vp.club_id IN ({ph}) AND vp.approval_status = 'Pending Approval'
        ORDER BY vp.created_at DESC LIMIT 6
    """, scoped_ids).fetchall() if scoped_ids else []

    upcoming_interviews = conn.execute(f"""
        SELECT ai.*, s.name as student_name, c.name as club_name
        FROM application_interviews ai
        JOIN students s ON ai.student_id = s.id
        JOIN clubs c ON ai.club_id = c.id
        JOIN volunteer_applications va ON ai.application_id = va.id
        WHERE ai.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') = 'Coordinator'
          AND ai.status IN ('Scheduled', 'Rescheduled')
        ORDER BY ai.interview_date ASC, ai.start_time ASC LIMIT 6
    """, scoped_ids).fetchall() if scoped_ids else []

    if filtered_club:
        recent_notifs = conn.execute("""
            SELECT * FROM notifications
            WHERE admin_id = ? AND (club_id = ? OR club_id IS NULL)
            ORDER BY created_at DESC LIMIT 6
        """, (admin['id'], filtered_club['id'])).fetchall()
    else:
        recent_notifs = conn.execute("""
            SELECT * FROM notifications WHERE admin_id = ? ORDER BY created_at DESC LIMIT 6
        """, (admin['id'],)).fetchall()

    instructions = conn.execute(f"""
        SELECT * FROM (
            SELECT 'Faculty Admin' as sender_role, fi.title, fi.instruction_text as body, fi.created_at as created_at, c.name as club_name
            FROM faculty_instructions fi LEFT JOIN clubs c ON fi.target_club_id = c.id
            WHERE fi.target_role IN ('Club Secretary', 'All Club Members') AND (fi.target_club_id IS NULL OR fi.target_club_id IN ({ph}))
            UNION ALL
            SELECT 'Club President' as sender_role, pi.title, pi.instructions as body, pi.created_at as created_at, c.name as club_name
            FROM president_instructions pi JOIN clubs c ON pi.club_id = c.id
            WHERE pi.club_id IN ({ph}) AND pi.target_role IN ('Club Secretary', 'All')
        ) ORDER BY created_at DESC LIMIT 8
    """, scoped_ids + scoped_ids).fetchall() if scoped_ids else []

    conn.close()
    return render_template('secretary_dashboard.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           president_name=leaders['president_name'],
                           coordinators=coordinators, volunteers_team=volunteers_team,
                           unread_notif_count=unread_notif_count, active_page='dashboard',
                           total_coordinators=total_coordinators, total_volunteers=total_volunteers,
                           active_requirements=active_requirements, pending_req_approvals=pending_req_approvals,
                           upcoming_events=upcoming_events, pending_coord_apps=pending_coord_apps,
                           accepted_coord_apps=accepted_coord_apps, rejected_coord_apps=rejected_coord_apps,
                           recent_coord_apps=recent_coord_apps, pending_reqs_list=pending_reqs_list,
                           upcoming_interviews=upcoming_interviews, recent_notifs=recent_notifs,
                           instructions=instructions)


@app.route('/secretary/coordinators')
def secretary_coordinators():
    """Dedicated Coordinator Management view for Secretary: details, performance, responsibilities, assign."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()
    coordinators = conn.execute(f"""
        SELECT a.*, GROUP_CONCAT(c.name, ' & ') as club_name,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.club_id IN ({ph}) AND COALESCE(va.applied_position, 'Volunteer') = 'Volunteer' AND va.status IN ('Accepted', 'Selected')) as accepted_vols,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.club_id IN ({ph}) AND COALESCE(va.applied_position, 'Volunteer') = 'Volunteer' AND va.status = 'Rejected') as rejected_vols,
               (SELECT COUNT(*) FROM volunteer_duties vd WHERE vd.coordinator_id = a.id AND vd.club_id IN ({ph})) as assigned_duties,
               (SELECT la.responsibility FROM leadership_appointments la WHERE la.admin_id = a.id AND la.status = 'Active' ORDER BY la.id DESC LIMIT 1) as responsibility
        FROM admins a
        JOIN clubs c ON (c.id = a.assigned_club_id OR c.id IN (SELECT aca2.club_id FROM authority_club_assignments aca2 WHERE aca2.admin_id = a.id AND aca2.role = 'Coordinator'))
        WHERE c.id IN ({ph}) AND a.role IN ('Club Coordinator', 'Coordinator') AND a.status = 'Active'
        GROUP BY a.id
        ORDER BY club_name ASC, a.full_name ASC
    """, scoped_ids + scoped_ids + scoped_ids + scoped_ids).fetchall() if scoped_ids else []
    students_list = conn.execute("SELECT id, name, roll_no, department, year FROM students ORDER BY name ASC").fetchall()
    conn.close()
    return render_template('secretary_coordinators.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='coordinators',
                           coordinators=coordinators, students_list=students_list)


@app.route('/secretary/volunteer-requirements', methods=['GET', 'POST'])
@app.route('/secretary/requirements', methods=['GET', 'POST'])
def secretary_volunteer_requirements():
    """Secretary publishes Volunteer/Coordinator OR forwards Secretary requirements to President; also reviews Coordinator requests."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_secretary()
    if not admin:
        flash("Access Denied.", "danger")
        return redirect(url_for('unified_login'))

    club_ids = get_secretary_club_ids(assigned_clubs)
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()

    if request.method == 'POST':
        club_id = request.form.get('club_id', type=int) or (scoped_ids[0] if scoped_ids else None)
        if club_id not in club_ids:
            conn.close()
            flash("Unauthorized club selection.", "danger")
            return redirect(url_for('secretary_volunteer_requirements'))

        position_type = request.form.get('position_type', 'Volunteer').strip()
        if position_type not in ('Coordinator', 'Volunteer', 'Secretary'):
            position_type = 'Volunteer'
        eligibility = YEAR_BY_POSITION.get(position_type, 'Open')
        title = request.form.get('title', '').strip() or position_type
        members_required = max(1, request.form.get('members_required', type=int) or 5)
        responsibilities = request.form.get('responsibilities', '').strip()
        skills_required = request.form.get('skills_required', '').strip()
        required_campus = request.form.get('required_campus', 'VIT Bibwewadi').strip()
        deadline = request.form.get('deadline', '').strip()
        event_id = request.form.get('event_id', type=int)

        coord_row = conn.execute("""
            SELECT id FROM admins
            WHERE status = 'Active' AND role IN ('Club Coordinator', 'Coordinator')
              AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'Coordinator'))
            LIMIT 1
        """, (club_id, club_id)).fetchone()
        coord_id = coord_row['id'] if coord_row else None
        club_row = conn.execute("SELECT name FROM clubs WHERE id = ?", (club_id,)).fetchone()

        if position_type == 'Secretary':
            # Forward Secretary requirement to Club President for approval
            conn.execute("""
                INSERT INTO volunteer_positions (
                    club_id, coordinator_id, event_id, created_by_secretary_id,
                    published_by_admin_id, published_by_role, created_by_name, position_type, eligibility,
                    recruitment_title, title, responsibilities, skills_required,
                    members_required, vacancies, required_campus, opening_date, deadline,
                    status, approval_status, forwarded_to_role
                ) VALUES (?, ?, ?, ?, ?, 'Club Secretary', ?, 'Secretary', ?, ?, ?, ?, ?, ?, ?, ?, date('now'), ?, 'Draft', 'Pending Approval', 'Club President')
            """, (club_id, coord_id, event_id, admin['id'], admin['id'], admin['full_name'], eligibility,
                  f"{title} (Secretary)", title, responsibilities, skills_required,
                  members_required, members_required, required_campus, deadline))
            for pr in conn.execute("""
                SELECT DISTINCT id FROM admins
                WHERE status = 'Active' AND role IN ('Club President', 'President')
                  AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'President'))
            """, (club_id, club_id)).fetchall():
                conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, ?, ?, 'info', '/president/positions')",
                             (pr['id'], club_id, f"Secretary Requirement Forwarded by {admin['full_name']}", f"{club_row['name']}: {title} ({members_required} openings)."))
            conn.commit()
            flash(f"Secretary requirement '{title}' forwarded to Club President for approval!", "success")
            conn.close()
            return redirect(url_for('secretary_volunteer_requirements', club_id=club_filter))

        conn.execute("""
            INSERT INTO volunteer_positions (
                club_id, coordinator_id, event_id, created_by_secretary_id,
                published_by_admin_id, published_by_role, created_by_name, position_type, eligibility,
                recruitment_title, title, responsibilities, skills_required,
                members_required, vacancies, required_campus, opening_date, deadline,
                status, approval_status
            ) VALUES (?, ?, ?, ?, ?, 'Club Secretary', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, date('now'), ?, 'Open', 'Approved')
        """, (club_id, coord_id, event_id, admin['id'], admin['id'], admin['full_name'], position_type, eligibility,
              f"{title} ({position_type})", title, responsibilities, skills_required,
              members_required, members_required, required_campus, deadline))

        for st in conn.execute("SELECT id FROM students").fetchall():
            conn.execute("""
                INSERT INTO notifications (student_id, club_id, title, message, type, link)
                VALUES (?, ?, ?, ?, 'info', '/student/requirements')
            """, (st['id'], club_id,
                  f"New {position_type} Opportunity: {club_row['name']}",
                  f"{club_row['name']} requires {members_required} {position_type}(s) for '{title}'. Deadline: {deadline or 'Open'}."))

        for co in conn.execute("""
            SELECT DISTINCT id FROM admins
            WHERE status = 'Active' AND role IN ('Club Coordinator', 'Coordinator')
              AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'Coordinator'))
        """, (club_id, club_id)).fetchall():
            conn.execute("""
                INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                VALUES (?, ?, ?, ?, 'info', '/coordinator/requirements')
            """, (co['id'], club_id,
                  f"New {position_type} Requirement Published by Secretary",
                  f"Secretary has requested {members_required} {position_type}(s) for {club_row['name']}: {responsibilities}"))

        conn.commit()
        flash(f"Published {position_type} requirement ({members_required} needed)!", "success")
        conn.close()
        return redirect(url_for('secretary_volunteer_requirements', club_id=club_filter))

    events = conn.execute(f"SELECT id, title, club_id FROM events WHERE club_id IN ({ph}) ORDER BY date DESC", scoped_ids).fetchall() if scoped_ids else []
    requirements = conn.execute(f"""
        SELECT vp.*, c.name as club_name, e.title as event_name,
               COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Club Leadership') as creator_name,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id) as app_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status IN ('Accepted', 'Selected')) as accepted_count
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN events e ON vp.event_id = e.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE vp.club_id IN ({ph})
        ORDER BY CASE WHEN COALESCE(vp.approval_status, 'Approved') = 'Pending Approval' THEN 0 ELSE 1 END, vp.created_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    conn.close()
    return render_template('secretary_volunteer_requirements.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='requirements',
                           requirements=requirements, events=events)


@app.route('/secretary/requirements/<int:pos_id>/review', methods=['POST'])
def secretary_review_requirement(pos_id):
    """Secretary Approves, Rejects, or Edits a Coordinator-submitted requirement."""
    admin, assigned_clubs, _, _ = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))
    action = request.form.get('action', '').strip()  # Approve, Reject
    title = request.form.get('title', '').strip()
    members_required = request.form.get('members_required', type=int)
    notes = request.form.get('review_notes', '').strip()

    conn = get_db_connection()
    vp = conn.execute("SELECT vp.*, c.name as club_name FROM volunteer_positions vp JOIN clubs c ON vp.club_id = c.id WHERE vp.id = ?", (pos_id,)).fetchone()
    if vp and vp['club_id'] in get_secretary_club_ids(assigned_clubs):
        new_title = title or vp['title']
        new_vac = members_required if members_required and members_required > 0 else (vp['members_required'] or vp['vacancies'] or 5)
        if action == 'Approve':
            conn.execute("""
                UPDATE volunteer_positions
                SET title = ?, recruitment_title = ?, members_required = ?, vacancies = ?,
                    approval_status = 'Approved', status = 'Open',
                    reviewed_by_admin_id = ?, review_notes = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (new_title, f"{new_title} ({vp['position_type'] or 'Coordinator'})", new_vac, new_vac,
                  admin['id'], notes or 'Approved & Published by Secretary', pos_id))
            if vp['published_by_admin_id']:
                conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'Requirement Approved!', ?, 'success', '/coordinator/requirements')",
                             (vp['published_by_admin_id'], vp['club_id'], f"Secretary {admin['full_name']} approved your requirement '{new_title}' for {vp['club_name']}."))
            for st in conn.execute("SELECT id FROM students").fetchall():
                conn.execute("INSERT INTO notifications (student_id, club_id, title, message, type, link) VALUES (?, ?, ?, ?, 'info', '/student/requirements')",
                             (st['id'], vp['club_id'], f"New {vp['position_type']} Requirement: {vp['club_name']}", f"{new_title} ({new_vac} openings) is open for applications."))
            flash(f"Requirement '{new_title}' approved and published to Student Dashboard!", "success")
        elif action == 'Reject':
            conn.execute("""
                UPDATE volunteer_positions
                SET approval_status = 'Rejected', status = 'Closed',
                    reviewed_by_admin_id = ?, review_notes = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (admin['id'], notes or 'Declined by Secretary', pos_id))
            if vp['published_by_admin_id']:
                conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type) VALUES (?, ?, 'Requirement Update', ?, 'warning')",
                             (vp['published_by_admin_id'], vp['club_id'], f"Secretary declined requirement '{vp['title']}'. {notes}"))
            flash("Coordinator requirement rejected.", "info")
        conn.commit()
    conn.close()
    return redirect(url_for('secretary_volunteer_requirements'))


@app.route('/secretary/volunteer-requirements/<int:pos_id>/toggle', methods=['POST'])
def secretary_toggle_vol_requirement(pos_id):
    admin, assigned_clubs, _, _ = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    vp = conn.execute("SELECT * FROM volunteer_positions WHERE id = ?", (pos_id,)).fetchone()
    if vp and vp['club_id'] in get_secretary_club_ids(assigned_clubs):
        new_st = 'Closed' if vp['status'] == 'Open' else 'Open'
        conn.execute("UPDATE volunteer_positions SET status = ? WHERE id = ?", (new_st, pos_id))
        conn.commit()
    conn.close()
    return redirect(url_for('secretary_volunteer_requirements'))


@app.route('/secretary/applications')
def secretary_applications():
    """Secretary Received Applications: Shows Coordinator applications for the Secretary's assigned club(s) with club filter."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))

    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    status_filter = request.args.get('status', 'All').strip()

    conn = get_db_connection()
    query = f"""
        SELECT va.*, s.name as student_name, s.roll_no as student_code, s.email as student_email,
               s.department as student_dept, s.year as student_year, s.profile_picture as student_photo,
               COALESCE(NULLIF(va.resume_path, ''), s.resume_url) as effective_resume_path,
               c.name as club_name, COALESCE(vp.title, va.preferred_position, va.applied_position) as req_title
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') = 'Coordinator'
          AND COALESCE(NULLIF(TRIM(va.approving_authority_role), ''), 'Secretary') = 'Secretary'
          AND (va.assigned_approver_id = ? OR va.assigned_approver_id IS NULL)
    """
    params = list(scoped_ids) + [admin['id']]
    if status_filter and status_filter != 'All':
        if status_filter == 'Pending':
            query += " AND va.status IN ('Pending', 'Submitted', 'Under Review')"
        elif status_filter in ('Accepted', 'Shortlisted'):
            query += " AND va.status IN ('Accepted', 'Shortlisted')"
        else:
            query += " AND va.status = ?"
            params.append(status_filter)
    query += " ORDER BY va.applied_at DESC"
    applications = conn.execute(query, params).fetchall() if scoped_ids else []
    conn.close()

    return render_template('secretary_applications.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='applications',
                           applications=applications, status_filter=status_filter)


@app.route('/secretary/applications/<int:app_id>/decision', methods=['POST'])
def secretary_application_decision(app_id):
    """Secretary can ONLY approve/reject Coordinator applications for their assigned club."""
    admin, assigned_clubs, _, _ = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))

    decision = request.form.get('decision', '').strip()
    remarks = request.form.get('remarks', '').strip()

    conn = get_db_connection()
    app_rec = conn.execute("SELECT va.*, c.name as club_name FROM volunteer_applications va JOIN clubs c ON va.club_id = c.id WHERE va.id = ?", (app_id,)).fetchone()
    if not app_rec or app_rec['club_id'] not in get_secretary_club_ids(assigned_clubs):
        conn.close()
        flash("Unauthorized: Application not found for your assigned club.", "danger")
        return redirect(url_for('secretary_applications')), 403

    pos_type = (app_rec['applied_position'] or 'Volunteer').strip()
    if pos_type != 'Coordinator':
        conn.close()
        flash(f"Authority Rule: {pos_type} applications must be approved by {AUTHORITY_BY_POSITION.get(pos_type, 'higher authority')}.", "danger")
        return redirect(url_for('secretary_applications')), 403

    if app_rec['assigned_approver_id'] and app_rec['assigned_approver_id'] != admin['id']:
        conn.close()
        flash("Unauthorized: This Coordinator application is assigned to another Secretary.", "danger")
        return redirect(url_for('secretary_applications')), 403

    student = conn.execute("SELECT * FROM students WHERE id = ?", (app_rec['student_id'],)).fetchone()
    if is_self_application(admin, student):
        conn.close()
        flash("Security Rule: You cannot approve or reject your own application.", "danger")
        return redirect(url_for('secretary_applications')), 403
    if decision == 'Accept':
        shortlist_note = remarks or 'Shortlisted for interview by Club Secretary'
        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Accepted', final_decision = 'Shortlisted', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?, assigned_approver_id = COALESCE(assigned_approver_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (shortlist_note, admin['full_name'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Accepted', shortlist_note, 'Club Secretary', admin['id'])
        conn.execute("""
            INSERT INTO notifications (student_id, club_id, title, message, type, link)
            VALUES (?, ?, 'Application Shortlisted!', ?, 'success', '/my-applications')
        """, (student['id'], app_rec['club_id'],
              f"Congratulations! Your Coordinator application ({app_rec['application_code'] or app_id}) for {app_rec['club_name']} has been shortlisted for the next stage. {shortlist_note}"))
        flash(f"Shortlisted {student['name']} for Coordinator in {app_rec['club_name']}! You can now schedule their interview.", "success")
    elif decision == 'Pending':
        pend_note = remarks or 'Marked Pending Review'
        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Pending', final_decision = 'Pending', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?, assigned_approver_id = COALESCE(assigned_approver_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (pend_note, admin['full_name'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Pending', pend_note, 'Club Secretary', admin['id'])
        conn.execute("""
            INSERT INTO notifications (student_id, club_id, title, message, type, link)
            VALUES (?, ?, 'Application Status: Pending', ?, 'info', '/my-applications')
        """, (student['id'], app_rec['club_id'], f"Your Coordinator application for {app_rec['club_name']} is Pending review. {pend_note}"))
        flash("Coordinator application marked Pending.", "info")
    elif decision == 'Reject':
        rej_note = remarks or 'Not selected'
        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Rejected', final_decision = 'Rejected', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?, assigned_approver_id = COALESCE(assigned_approver_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP, result_published_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (rej_note, admin['full_name'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Rejected', rej_note, 'Club Secretary', admin['id'])
        conn.execute("""
            INSERT INTO notifications (student_id, club_id, title, message, type, link)
            VALUES (?, ?, 'Coordinator Application Update', ?, 'warning', '/my-applications')
        """, (student['id'], app_rec['club_id'], f"Your Coordinator application for {app_rec['club_name']} has been rejected. Remarks: {rej_note}"))
        flash("Coordinator application rejected.", "info")

    conn.commit()
    conn.close()
    return redirect(url_for('secretary_applications'))


@app.route('/secretary/events', methods=['GET', 'POST'])
def secretary_events():
    """Secretary Events & Estimated Expenses Proposal Management."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))

    club_ids = get_secretary_club_ids(assigned_clubs)
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()

    if request.method == 'POST':
        club_id = request.form.get('club_id', type=int)
        if club_id not in club_ids:
            conn.close()
            flash("Unauthorized club.", "danger")
            return redirect(url_for('secretary_events'))

        title = request.form.get('title', '').strip()
        description = request.form.get('description', '').strip()
        event_date = request.form.get('date', '').strip()
        start_time = request.form.get('start_time', '').strip()
        end_time = request.form.get('end_time', '').strip()
        venue = request.form.get('venue', '').strip()
        campus = request.form.get('campus', 'VIT Bibwewadi').strip()
        expected_participants = request.form.get('expected_participants', type=int) or 50
        required_materials = request.form.get('required_materials', '').strip()
        instructions = request.form.get('instructions', '').strip()
        reg_details = request.form.get('registration_deadline', '').strip()
        volunteers_req = request.form.get('volunteers_required', type=int) or 10

        food_budget = float(request.form.get('food_budget') or 0)
        decoration_budget = float(request.form.get('decoration_budget') or 0)
        technical_budget = float(request.form.get('technical_budget') or 0)
        other_expenses = float(request.form.get('other_expenses') or 0)

        item_names = request.form.getlist('item_name[]')
        item_qtys = request.form.getlist('item_qty[]')
        item_costs = request.form.getlist('item_cost[]')
        items_sum = 0.0
        parsed_items = []
        for nm, qt, cs in zip(item_names, item_qtys, item_costs):
            if nm.strip():
                q_int = int(qt or 1)
                c_flt = float(cs or 0)
                items_sum += c_flt
                parsed_items.append((nm.strip(), q_int, c_flt))

        total_estimated_cost = items_sum + food_budget + decoration_budget + technical_budget + other_expenses
        poster_path = save_uploaded_file(request.files.get('poster_file'), 'event_posters', f'poster_{club_id}')
        time_display = f"{start_time} - {end_time}" if (start_time and end_time) else (start_time or '10:00 AM')

        cur = conn.cursor()
        cur.execute("""
            INSERT INTO events (
                club_id, title, description, date, time, start_time, end_time, venue, campus,
                capacity, expected_participants, volunteers_required, required_materials,
                food_budget, decoration_budget, technical_budget, other_expenses, total_estimated_cost,
                poster_image, instructions, registration_deadline, status, faculty_status,
                created_by_secretary_id, submitted_by_role, submitted_by_admin_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending Approval', 'Pending Faculty Approval', ?, 'Club Secretary', ?)
        """, (club_id, title, description, event_date, time_display, start_time, end_time, venue, campus,
              expected_participants, expected_participants, volunteers_req, required_materials,
              food_budget, decoration_budget, technical_budget, other_expenses, total_estimated_cost,
              poster_path, instructions, reg_details, admin['id'], admin['id']))
        ev_id = cur.lastrowid

        for nm, q_int, c_flt in parsed_items:
            conn.execute("INSERT INTO event_expenses (event_id, item_name, quantity, estimated_cost) VALUES (?, ?, ?, ?)", (ev_id, nm, q_int, c_flt))

        for fa in conn.execute("SELECT id FROM admins WHERE role = 'Faculty Admin' AND status = 'Active'").fetchall():
            conn.execute("""
                INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                VALUES (?, ?, 'New Event & Budget Request', ?, 'info', '/admin/events')
            """, (fa['id'], club_id, f"Secretary submitted event '{title}' (Est. Cost: INR {total_estimated_cost:,.0f}) for Faculty approval."))

        conn.commit()
        flash(f"Event '{title}' submitted with Total Estimated Cost INR {total_estimated_cost:,.0f} for Faculty Admin approval!", "success")
        conn.close()
        return redirect(url_for('secretary_events'))

    events_rows = conn.execute(f"""
        SELECT e.*, c.name as club_name
        FROM events e JOIN clubs c ON e.club_id = c.id
        WHERE e.club_id IN ({ph})
        ORDER BY e.created_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    events = []
    for er in events_rows:
        d = dict(er)
        d['items'] = conn.execute("SELECT * FROM event_expenses WHERE event_id = ?", (er['id'],)).fetchall()
        events.append(d)
    conn.close()
    return render_template('secretary_events.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='events', events=events)


@app.route('/secretary/events/<int:event_id>/delete', methods=['POST'])
def secretary_delete_event(event_id):
    admin, assigned_clubs, _, _ = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    ev = conn.execute("SELECT club_id FROM events WHERE id = ?", (event_id,)).fetchone()
    if ev and ev['club_id'] in get_secretary_club_ids(assigned_clubs):
        conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
        conn.commit()
        flash("Event deleted.", "info")
    conn.close()
    return redirect(url_for('secretary_events'))


@app.route('/secretary/events/<int:event_id>/edit', methods=['POST'])
def secretary_edit_event(event_id):
    admin, assigned_clubs, _, _ = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    ev = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if ev and ev['club_id'] in get_secretary_club_ids(assigned_clubs):
        title = request.form.get('title', ev['title']).strip()
        date = request.form.get('date', ev['date']).strip()
        venue = request.form.get('venue', ev['venue']).strip()
        desc = request.form.get('description', ev['description']).strip()
        conn.execute("UPDATE events SET title = ?, date = ?, venue = ?, description = ? WHERE id = ?", (title, date, venue, desc, event_id))
        conn.commit()
        flash("Event updated.", "success")
    conn.close()
    return redirect(url_for('secretary_events'))


@app.route('/secretary/instructions', methods=['GET', 'POST'])
def secretary_instructions():
    """Secretary Instructions to Coordinators & Problem Reporting to President."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))

    club_ids = get_secretary_club_ids(assigned_clubs)
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()

    if request.method == 'POST':
        club_id = request.form.get('club_id', type=int) or (scoped_ids[0] if scoped_ids else None)
        coord_id = request.form.get('coordinator_id', type=int)
        event_name = request.form.get('event_name', '').strip()
        inst_text = request.form.get('instructions', '').strip()
        deadline = request.form.get('deadline', '').strip()
        priority = request.form.get('priority', 'Medium').strip()
        if club_id in club_ids and coord_id and inst_text:
            conn.execute("""
                INSERT INTO secretary_instructions (secretary_id, coordinator_id, club_id, event_name, instructions, deadline, priority, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending')
            """, (admin['id'], coord_id, club_id, event_name, inst_text, deadline, priority))
            conn.execute("""
                INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                VALUES (?, ?, ?, ?, 'info', '/coordinator/notifications')
            """, (coord_id, club_id, f"Secretary Instruction ({priority}): {event_name or 'Club Operations'}", inst_text))
            conn.commit()
            flash("Instruction sent to Coordinator!", "success")
        conn.close()
        return redirect(url_for('secretary_instructions', club_id=club_filter))

    coordinators = conn.execute(f"""
        SELECT a.id, a.full_name, a.assigned_club_id, GROUP_CONCAT(c.name, ' & ') as club_name
        FROM admins a
        JOIN clubs c ON (c.id = a.assigned_club_id OR c.id IN (SELECT aca2.club_id FROM authority_club_assignments aca2 WHERE aca2.admin_id = a.id AND aca2.role = 'Coordinator'))
        WHERE c.id IN ({ph}) AND a.role IN ('Club Coordinator', 'Coordinator') AND a.status = 'Active'
        GROUP BY a.id
        ORDER BY a.full_name ASC
    """, scoped_ids).fetchall() if scoped_ids else []
    instructions_list = conn.execute(f"""
        SELECT si.*, c.name as club_name, a.full_name as coordinator_name
        FROM secretary_instructions si
        JOIN clubs c ON si.club_id = c.id
        JOIN admins a ON si.coordinator_id = a.id
        WHERE si.club_id IN ({ph})
        ORDER BY si.created_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    conn.close()
    return render_template('secretary_instructions.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='instructions',
                           coordinators=coordinators, instructions_list=instructions_list)


@app.route('/secretary/notifications')
def secretary_notifications():
    admin, assigned_clubs, active_club, unread_notif_count = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    conn = get_db_connection()
    if filtered_club:
        notifs = conn.execute("SELECT * FROM notifications WHERE admin_id = ? AND (club_id = ? OR club_id IS NULL) ORDER BY created_at DESC LIMIT 50", (admin['id'], filtered_club['id'])).fetchall()
    else:
        notifs = conn.execute("SELECT * FROM notifications WHERE admin_id = ? ORDER BY created_at DESC LIMIT 50", (admin['id'],)).fetchall()
    conn.close()
    return render_template('secretary_notifications.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='notifications', notifs=notifs)


@app.route('/secretary/notifications/read-all', methods=['POST'])
def secretary_mark_all_notifs_read():
    admin, _, _, _ = get_current_secretary()
    if admin:
        conn = get_db_connection()
        conn.execute("UPDATE notifications SET is_read = 1 WHERE admin_id = ?", (admin['id'],))
        conn.commit()
        conn.close()
    return redirect(url_for('secretary_notifications'))


@app.route('/secretary/notifications/<int:notif_id>/read', methods=['POST'])
def secretary_mark_notif_read(notif_id):
    admin, _, _, _ = get_current_secretary()
    if admin:
        conn = get_db_connection()
        conn.execute("UPDATE notifications SET is_read = 1 WHERE id = ? AND admin_id = ?", (notif_id, admin['id']))
        conn.commit()
        conn.close()
    return redirect(url_for('secretary_notifications'))


@app.route('/secretary/profile', methods=['GET', 'POST'])
def secretary_profile():
    admin, assigned_clubs, active_club, unread_notif_count = get_current_secretary()
    if not admin:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    if request.method == 'POST':
        full_name = request.form.get('full_name', '').strip()
        email = request.form.get('email', '').strip()
        phone = request.form.get('phone', '').strip()
        if full_name and email:
            conn.execute("UPDATE admins SET full_name = ?, email = ?, phone = ? WHERE id = ?", (full_name, email, phone, admin['id']))
            conn.commit()
            session['admin_name'] = full_name
            flash("Secretary profile updated!", "success")
            admin = conn.execute("SELECT * FROM admins WHERE id = ?", (admin['id'],)).fetchone()
    conn.close()
    return render_template('secretary_profile.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=active_club,
                           unread_notif_count=unread_notif_count, active_page='profile')


# --- OPTION 2: STUDENT INTERVIEW SLOT BOOKING ROUTES ---
@app.route('/student/applications/<int:reg_id>/book-slot')
@student_required
def view_book_slot(reg_id):
    student_id = session.get('student_id')
    conn = get_db_connection()

    app_record = conn.execute("""
        SELECT r.*, c.name as club_name, s.name as student_name
        FROM club_registrations r
        JOIN clubs c ON r.club_id = c.id
        JOIN students s ON r.student_id = s.id
        WHERE r.id = ? AND r.student_id = ?
    """, (reg_id, student_id)).fetchone()

    if not app_record:
        conn.close()
        flash('Application record not found.', 'danger')
        return redirect(url_for('student_applications'))

    # Fetch available slots for this club
    slots = conn.execute("""
        SELECT * FROM interview_slots
        WHERE club_id = ?
        ORDER BY slot_date ASC, slot_time ASC
    """, (app_record['club_id'],)).fetchall()

    conn.close()
    return render_template('book_slot.html', app_record=app_record, slots=slots)


@app.route('/student/applications/<int:reg_id>/book-slot/<int:slot_id>', methods=['POST'])
@student_required
def book_interview_slot(reg_id, slot_id):
    student_id = session.get('student_id')
    conn = get_db_connection()

    slot = conn.execute("SELECT * FROM interview_slots WHERE id = ?", (slot_id,)).fetchone()
    if not slot or slot['booked_by_student_id']:
        conn.close()
        flash('This slot has already been booked by another candidate. Please select another slot.', 'warning')
        return redirect(url_for('view_book_slot', reg_id=reg_id))

    # Free previously booked slot if student is rescheduling
    conn.execute("""
        UPDATE interview_slots
        SET booked_by_student_id = NULL, registration_id = NULL
        WHERE registration_id = ?
    """, (reg_id,))

    # Book new slot
    conn.execute("""
        UPDATE interview_slots
        SET booked_by_student_id = ?, registration_id = ?, status = 'Booked'
        WHERE id = ?
    """, (student_id, reg_id, slot_id))

    # Update student's application record with interview details & status
    conn.execute("""
        UPDATE club_registrations SET
            status = 'Interview Scheduled',
            interview_date = ?,
            interview_time = ?,
            interview_venue = ?
        WHERE id = ?
    """, (slot['slot_date'], slot['slot_time'], slot['venue'], reg_id))

    # Notify student
    conn.execute("""
        INSERT INTO notifications (student_id, title, message, type)
        VALUES (?, 'Interview Slot Confirmed', ?, 'success')
    """, (student_id, f"Your interview for {slot['slot_date']} at {slot['slot_time']} ({slot['venue']}) is confirmed!"))

    conn.commit()
    conn.close()

    flash(f"Success! Interview slot confirmed for {slot['slot_date']} at {slot['slot_time']}.", 'success')
    return redirect(url_for('student_applications'))



# =============================================================
# MASTER 5-TIER ROLE-BASED SYSTEM ROUTES & ACTIONS
# =============================================================

# Upload folder configuration
RESUME_UPLOAD_FOLDER = get_upload_dir('resumes')
app.config['RESUME_UPLOAD_FOLDER'] = RESUME_UPLOAD_FOLDER
app.config['UPLOAD_FOLDER'] = RESUME_UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB max

ALLOWED_RESUME_EXTENSIONS = {'pdf', 'doc', 'docx'}
def allowed_resume_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_RESUME_EXTENSIONS

# -------------------------------------------------------------
# 1. UNIFIED LOGIN & ROLE REDIRECT
# -------------------------------------------------------------
@app.route('/unified-login', methods=['GET', 'POST'])
def unified_login():
    """Unified single-entry login portal with 5 distinct role selection and strict verification."""
    if request.method == 'POST':
        identifier = request.form.get('username_or_email', '').strip()
        password = request.form.get('password', '').strip()
        selected_role = request.form.get('selected_role', '').strip()  # Faculty Admin, Club President, Club Secretary, Club Coordinator, Student / Volunteer
        conn = get_db_connection()

        # If user selected Student / Volunteer
        if selected_role in ['Student / Volunteer', 'Student']:
            # Verify credentials in students table (case-insensitive Email / Roll No / PRN)
            student = conn.execute(
                "SELECT * FROM students WHERE LOWER(email) = LOWER(?) OR UPPER(roll_no) = UPPER(?) OR UPPER(COALESCE(prn_number, '')) = UPPER(?)",
                (identifier, identifier, identifier)
            ).fetchone()
            if student and check_password_hash(student['password'], password):
                session.clear()
                session.permanent = bool(request.form.get('remember_me'))
                session['student_id'] = student['id']
                session['student_name'] = student['name']
                session['student_email'] = student['email']
                session['user_role'] = 'Student'
                conn.close()
                flash(f"Welcome, {student['name']}! Logged in as Student / Volunteer.", "success")
                return redirect(url_for('student_dashboard'))
            
            # Check if this identifier exists in admins (role mismatch)
            admin_check = conn.execute("SELECT role FROM admins WHERE LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)", (identifier, identifier)).fetchone()
            conn.close()
            if admin_check:
                flash(f"Access Denied: This account is registered as '{admin_check['role']}'. Please select '{admin_check['role']}' from the role cards.", "warning")
            else:
                flash("Invalid credentials. Please verify your email / PRN and password.", "danger")
            return render_template('unified_login.html', selected_role=selected_role)

        # For Admin roles: Faculty Admin, Club President, Club Secretary, Club Coordinator
        admin = conn.execute("SELECT * FROM admins WHERE LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)", (identifier, identifier)).fetchone()
        
        # Check student table if not found in admins (role mismatch detection)
        if not admin:
            student_check = conn.execute("SELECT name FROM students WHERE LOWER(email) = LOWER(?) OR UPPER(roll_no) = UPPER(?) OR UPPER(COALESCE(prn_number, '')) = UPPER(?)", (identifier, identifier, identifier)).fetchone()
            conn.close()
            if student_check:
                flash(f"Role Mismatch: You are registered as a Student. Please choose the 'Student / Volunteer' login card.", "danger")
            else:
                flash("Account not found. Please verify your username / email.", "danger")
            return render_template('unified_login.html', selected_role=selected_role)

        # Verify password
        if not check_password_hash(admin['password'], password):
            conn.close()
            flash("Invalid password. Please try again.", "danger")
            return render_template('unified_login.html', selected_role=selected_role)

        # Verify role matches selected card
        user_role = admin['role']
        role_matches = False
        if selected_role == 'Faculty Admin' and user_role == 'Faculty Admin':
            role_matches = True
        elif selected_role == 'Club President' and user_role in ['Club President', 'President']:
            role_matches = True
        elif selected_role == 'Club Secretary' and user_role in ['Club Secretary', 'Secretary']:
            role_matches = True
        elif selected_role == 'Club Coordinator' and user_role in ['Club Coordinator', 'Coordinator']:
            role_matches = True
        elif not selected_role: # Fallback if direct POST
            role_matches = True

        if not role_matches:
            conn.close()
            flash(f"Role Mismatch! Your account has role '{user_role}', but you attempted to login through '{selected_role}'. Please choose the correct card.", "danger")
            return render_template('unified_login.html', selected_role=selected_role)

        if admin['status'] != 'Active':
            if admin['status'] == 'Merged' and admin['assigned_club_id']:
                norm_r = normalize_authority_role(admin['role'])
                unified_row = conn.execute("""
                    SELECT a.username FROM admins a
                    JOIN authority_club_assignments aca ON aca.admin_id = a.id
                    WHERE aca.club_id = ? AND aca.role = ? AND a.status = 'Active'
                    LIMIT 1
                """, (admin['assigned_club_id'], norm_r)).fetchone()
                conn.close()
                if unified_row:
                    flash(f"Unified Login Enabled: Technical Club and Coding Club now share ONE '{norm_r}' login. Please sign in with '{unified_row['username']}'.", "info")
                else:
                    flash("This authority account has been merged into the unified club portal login.", "warning")
                return render_template('unified_login.html', selected_role=selected_role)
            conn.close()
            flash("Your administrative account has been deactivated. Please contact Faculty Administration.", "danger")
            return render_template('unified_login.html', selected_role=selected_role)

        # Success - Set session with full assigned club IDs
        club_ids = get_authority_club_ids(conn, admin)
        session.clear()
        session.permanent = bool(request.form.get('remember_me'))
        session['admin_id'] = admin['id']
        session['admin_name'] = admin['full_name']
        session['admin_username'] = admin['username']
        session['admin_role'] = admin['role']
        session['assigned_club_id'] = club_ids[0] if club_ids else admin['assigned_club_id']
        session['assigned_club_ids'] = club_ids
        conn.execute("UPDATE admins SET last_login = CURRENT_TIMESTAMP WHERE id = ?", (admin['id'],))
        conn.commit()
        conn.close()

        flash(f"Welcome back, {admin['full_name']}! Authenticated as {admin['role']}.", "success")
        if admin['role'] == 'Faculty Admin':
            return redirect(url_for('admin_dashboard'))
        elif admin['role'] == 'Club President':
            return redirect(url_for('president_dashboard'))
        elif admin['role'] == 'Club Secretary':
            return redirect(url_for('secretary_dashboard'))
        elif admin['role'] in ['Club Coordinator', 'Coordinator']:
            return redirect(url_for('coordinator_dashboard'))
        return redirect(url_for('vit_dashboard'))

    return render_template('unified_login.html')


# -------------------------------------------------------------
# 2. HIERARCHY LEVEL A: FACULTY ADMIN – SUPER ADMINISTRATION CONSOLE
# -------------------------------------------------------------

def get_current_faculty_admin():
    """Verify authenticated active Faculty Admin and return (admin, unread_notif_count)."""
    admin_id = session.get('admin_id')
    if not admin_id or session.get('admin_role') != 'Faculty Admin':
        return None, 0
    conn = get_db_connection()
    admin = conn.execute("SELECT * FROM admins WHERE id = ? AND status = 'Active'", (admin_id,)).fetchone()
    if not admin or admin['role'] != 'Faculty Admin':
        conn.close()
        return None, 0
    row = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()
    unread = row['cnt'] if row else 0
    conn.close()
    return admin, unread


def log_faculty_audit(conn, admin, action, details, related_club_id=None, prev_val=None, new_val=None):
    """Append immutable institutional audit log entry."""
    conn.execute("""
        INSERT INTO audit_logs (actor_name, actor_role, user_id, action, details, related_club_id, previous_value, new_value)
        VALUES (?, 'Faculty Admin', ?, ?, ?, ?, ?, ?)
    """, (admin['full_name'] if admin else 'Faculty Admin', admin['id'] if admin else None,
          action, details, related_club_id, prev_val, new_val))


@app.route('/faculty-admin/dashboard')
@admin_required
def faculty_admin_dashboard():
    """Faculty Admin Central Management Overview Dashboard."""
    admin, unread_notif_count = get_current_faculty_admin()
    conn = get_db_connection()

    total_clubs = conn.execute("SELECT COUNT(*) as cnt FROM clubs").fetchone()['cnt']
    pending_club_requests = conn.execute("SELECT COUNT(*) as cnt FROM club_registration_requests WHERE status = 'Pending'").fetchone()['cnt']
    approved_clubs = conn.execute("SELECT COUNT(*) as cnt FROM clubs WHERE verification_status IN ('Verified Active', 'Approved', 'Active')").fetchone()['cnt']
    total_presidents = conn.execute("SELECT COUNT(*) as cnt FROM admins WHERE role IN ('Club President', 'President') AND status = 'Active'").fetchone()['cnt']
    total_secretaries = conn.execute("SELECT COUNT(*) as cnt FROM admins WHERE role IN ('Club Secretary', 'Secretary') AND status = 'Active'").fetchone()['cnt']
    total_coordinators = conn.execute("SELECT COUNT(*) as cnt FROM admins WHERE role IN ('Club Coordinator', 'Coordinator') AND status = 'Active'").fetchone()['cnt']
    total_volunteers = conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE COALESCE(applied_position, 'Volunteer') = 'Volunteer' AND status IN ('Accepted', 'Selected')").fetchone()['cnt']
    total_students = conn.execute("SELECT COUNT(*) as cnt FROM students").fetchone()['cnt']
    pending_applications = conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE status IN ('Submitted', 'Pending', 'Under Review')").fetchone()['cnt']
    total_events = conn.execute("SELECT COUNT(*) as cnt FROM events").fetchone()['cnt']
    pending_reports = conn.execute("SELECT COUNT(*) as cnt FROM reports_issues WHERE status IN ('Pending', 'In Progress', 'Reopened')").fetchone()['cnt']
    unresolved_issues = pending_reports

    cat_counts = {
        'Technical': conn.execute("SELECT COUNT(*) as cnt FROM clubs WHERE category LIKE '%Technical%'").fetchone()['cnt'],
        'Cultural': conn.execute("SELECT COUNT(*) as cnt FROM clubs WHERE category LIKE '%Cultural%' OR category LIKE '%Arts%' OR category LIKE '%Media%'").fetchone()['cnt'],
        'Sports': conn.execute("SELECT COUNT(*) as cnt FROM clubs WHERE category LIKE '%Sports%'").fetchone()['cnt'],
        'Social Service': conn.execute("SELECT COUNT(*) as cnt FROM clubs WHERE category LIKE '%Social%' OR category LIKE '%Community%'").fetchone()['cnt'],
        'Professional': conn.execute("SELECT COUNT(*) as cnt FROM clubs WHERE category LIKE '%Entrepreneurship%' OR category LIKE '%Professional%' OR category LIKE '%Business%'").fetchone()['cnt'],
    }

    club_teams = conn.execute("""
        SELECT c.id, c.name as club_name, c.category, c.verification_status,
               COALESCE(
                   (SELECT a.full_name FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club President', 'President') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'President')) LIMIT 1),
                   NULLIF(c.student_coordinator, ''), NULLIF(c.faculty_coordinator, ''), 'Pending Assignment'
               ) as president_name,
               COALESCE(
                   (SELECT a.full_name FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club Secretary', 'Secretary') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'Secretary') OR a.id IN (SELECT sca.secretary_id FROM secretary_club_assignments sca WHERE sca.club_id = c.id)) LIMIT 1),
                   (SELECT full_name FROM admins a WHERE a.id = c.secretary_id LIMIT 1),
                   'Pending Assignment'
               ) as secretary_name,
               (SELECT COUNT(*) FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club Coordinator', 'Coordinator') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'Coordinator'))) as coord_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.club_id = c.id AND COALESCE(va.applied_position, 'Volunteer') = 'Volunteer' AND va.status IN ('Accepted', 'Selected')) as volunteer_count
        FROM clubs c
        ORDER BY coord_count DESC, volunteer_count DESC, c.id ASC
        LIMIT 20
    """).fetchall()

    pending_pres_apps = conn.execute("""
        SELECT va.*, s.name as student_name, s.roll_no, s.department, c.name as club_name
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        WHERE COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') = 'President'
          AND va.status IN ('Submitted', 'Pending', 'Under Review')
        ORDER BY va.applied_at DESC LIMIT 8
    """).fetchall()

    pending_reqs = conn.execute("""
        SELECT vp.*, c.name as club_name,
               COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Club Leadership') as creator_name
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE COALESCE(vp.approval_status, 'Approved') = 'Pending Approval'
          AND (COALESCE(vp.forwarded_to_role, '') = 'Faculty Admin' OR COALESCE(vp.position_type, '') = 'President')
        ORDER BY vp.created_at DESC LIMIT 6
    """).fetchall()

    pending_events = conn.execute("""
        SELECT e.*, c.name as club_name
        FROM events e JOIN clubs c ON e.club_id = c.id
        WHERE COALESCE(e.faculty_status, 'Pending Faculty Approval') = 'Pending Faculty Approval'
        ORDER BY e.created_at DESC LIMIT 5
    """).fetchall()

    conn.close()
    return render_template('faculty_admin_dashboard.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='dashboard',
                           total_clubs=total_clubs, pending_club_requests=pending_club_requests,
                           approved_clubs=approved_clubs, total_presidents=total_presidents,
                           total_secretaries=total_secretaries, total_coordinators=total_coordinators,
                           total_volunteers=total_volunteers, total_students=total_students,
                           pending_applications=pending_applications, total_events=total_events,
                           pending_reports=pending_reports, unresolved_issues=unresolved_issues,
                           total_active_clubs=approved_clubs, total_active_volunteers=total_volunteers,
                           upcoming_events_cnt=total_events, pending_approvals=pending_club_requests + len(pending_pres_apps) + len(pending_reqs),
                           cat_counts=cat_counts, club_teams=club_teams,
                           pending_pres_apps=pending_pres_apps, pending_reqs=pending_reqs, pending_events=pending_events)


# --- 5. COMPLETE CLUB MANAGEMENT ---
@app.route('/admin/clubs')
@admin_required
def admin_clubs():
    admin, unread_notif_count = get_current_faculty_admin()
    search_q = request.args.get('q', '').strip()
    cat_filter = request.args.get('category', 'all')
    status_filter = request.args.get('status', 'all')
    sort_by = request.args.get('sort', 'name')
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 12

    conn = get_db_connection()
    query = """
        SELECT c.*,
               (SELECT a.full_name FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club President', 'President') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'President')) LIMIT 1) as president_name,
               (SELECT COUNT(*) FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club Coordinator', 'Coordinator') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'Coordinator'))) as coord_count,
               (SELECT COUNT(*) FROM club_registrations cr WHERE cr.club_id = c.id AND cr.status IN ('Selected', 'Approved', 'Active')) as member_count
        FROM clubs c WHERE 1=1
    """
    params = []
    if search_q:
        query += " AND (c.name LIKE ? OR c.description LIKE ? OR c.faculty_coordinator LIKE ?)"
        w = f"%{search_q}%"
        params.extend([w, w, w])
    if cat_filter != 'all':
        query += " AND c.category LIKE ?"
        params.append(f"%{cat_filter}%")
    if status_filter != 'all':
        query += " AND c.verification_status = ?"
        params.append(status_filter)

    if sort_by == 'members':
        query += " ORDER BY member_count DESC"
    elif sort_by == 'newest':
        query += " ORDER BY c.id DESC"
    else:
        query += " ORDER BY c.name ASC"

    all_clubs = conn.execute(query, params).fetchall()
    total_count = len(all_clubs)
    total_pages = max(1, (total_count + per_page - 1) // per_page)
    clubs_page = all_clubs[(page - 1) * per_page : page * per_page]

    categories = [r['category'] for r in conn.execute("SELECT DISTINCT category FROM clubs ORDER BY category").fetchall()]
    faculty_list = conn.execute("SELECT * FROM faculty_members WHERE status = 'Active' ORDER BY full_name").fetchall()
    conn.close()

    return render_template('faculty_clubs.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='clubs',
                           clubs=clubs_page, total_count=total_count, page=page, total_pages=total_pages,
                           categories=categories, faculty_list=faculty_list,
                           search_q=search_q, cat_filter=cat_filter, status_filter=status_filter, sort_by=sort_by)


@app.route('/admin/clubs/create', methods=['POST'])
@admin_required
def admin_create_club():
    admin, _ = get_current_faculty_admin()
    name = request.form.get('name', '').strip()
    category = request.form.get('category', 'Technical').strip()
    description = request.form.get('description', '').strip()
    faculty_coordinator = request.form.get('faculty_coordinator', '').strip()
    faculty_phone = request.form.get('faculty_phone', '').strip()
    email = request.form.get('email', '').strip()
    meeting_schedule = request.form.get('meeting_schedule', 'Every Friday, 4:30 PM').strip()
    meeting_location = request.form.get('meeting_location', 'Central Auditorium / Lab').strip()
    established_year = request.form.get('established_year', '2026').strip()
    icon = request.form.get('icon', 'fa-users').strip()

    if not name or not description or not faculty_coordinator:
        flash("Club Name, Description, and Faculty In-charge are required.", "danger")
        return redirect(url_for('admin_clubs'))

    conn = get_db_connection()
    dup = conn.execute("SELECT id FROM clubs WHERE LOWER(name) = LOWER(?)", (name,)).fetchone()
    if dup:
        conn.close()
        flash(f"Duplicate Club Prevented: '{name}' already exists.", "warning")
        return redirect(url_for('admin_clubs'))

    cur = conn.cursor()
    cur.execute("""
        INSERT INTO clubs (name, category, description, faculty_coordinator, faculty_phone,
                           student_coordinator, email, meeting_schedule, meeting_location,
                           icon, established_year, verification_status, approved_by)
        VALUES (?, ?, ?, ?, ?, 'Pending Appointment', ?, ?, ?, ?, ?, 'Verified Active', ?)
    """, (name, category, description, faculty_coordinator, faculty_phone, email,
          meeting_schedule, meeting_location, icon, established_year, admin['id']))
    cid = cur.lastrowid
    log_faculty_audit(conn, admin, 'Club Created', f"Created new institutional club '{name}' ({category})", related_club_id=cid, new_val='Verified Active')
    conn.commit()
    ensure_club_authorities(conn)
    conn.close()
    flash(f"Club '{name}' created and activated successfully!", "success")
    return redirect(url_for('admin_clubs'))


@app.route('/admin/clubs/<int:club_id>/status', methods=['POST'])
@admin_required
def admin_club_status(club_id):
    admin, _ = get_current_faculty_admin()
    new_status = request.form.get('status', 'Verified Active')
    conn = get_db_connection()
    club = conn.execute("SELECT name, verification_status FROM clubs WHERE id = ?", (club_id,)).fetchone()
    if not club:
        conn.close()
        flash("Club not found.", "danger")
        return redirect(url_for('admin_clubs'))

    prev_status = club['verification_status']
    conn.execute("UPDATE clubs SET verification_status = ?, approved_by = ? WHERE id = ?", (new_status, admin['id'], club_id))
    log_faculty_audit(conn, admin, f'Club {new_status}', f"Changed status of '{club['name']}' from {prev_status} to {new_status}",
                      related_club_id=club_id, prev_val=prev_status, new_val=new_status)
    conn.commit()
    conn.close()
    flash(f"Club '{club['name']}' updated to '{new_status}'.", "info")
    return redirect(url_for('admin_clubs'))


# --- 6. CLUB REGISTRATION REQUESTS ---
@app.route('/clubs/propose', methods=['POST'])
def propose_new_club():
    """Allow students to submit a new club registration proposal for Faculty Admin approval."""
    student_id = session.get('student_id')
    if not student_id:
        flash("Please sign in as a student to propose a new club.", "warning")
        return redirect(url_for('unified_login'))

    proposed_name = request.form.get('proposed_club_name', '').strip()
    category = request.form.get('category', 'Technical').strip()
    description = request.form.get('description', '').strip()
    proposed_faculty = request.form.get('proposed_faculty_incharge', '').strip()
    faculty_email = request.form.get('faculty_email', '').strip()
    department = request.form.get('department', '').strip()

    if not proposed_name or not description or not proposed_faculty:
        flash("Proposed Club Name, Description, and Faculty In-charge are required.", "danger")
        return redirect(request.referrer or url_for('clubs'))

    conn = get_db_connection()
    stud = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    conn.execute("""
        INSERT INTO club_registration_requests (
            proposed_club_name, category, description, proposed_faculty_incharge, faculty_email,
            proposed_president_name, applicant_student_id, applicant_email, department, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending')
    """, (proposed_name, category, description, proposed_faculty, faculty_email,
          stud['name'], stud['id'], stud['email'], department or stud['department']))

    # Notify all Faculty Admins
    for fa in conn.execute("SELECT id FROM admins WHERE role = 'Faculty Admin' AND status = 'Active'").fetchall():
        conn.execute("""
            INSERT INTO notifications (admin_id, title, message, type, link)
            VALUES (?, 'New Club Registration Request', ?, 'info', '/admin/club-requests')
        """, (fa['id'], f"{stud['name']} submitted a proposal to register '{proposed_name}' ({category})."))
    conn.commit()
    conn.close()
    flash(f"Proposal for '{proposed_name}' submitted to Faculty Administration for review!", "success")
    return redirect(request.referrer or url_for('clubs'))


@app.route('/admin/club-requests')
@admin_required
def admin_club_requests():
    admin, unread_notif_count = get_current_faculty_admin()
    status_filter = request.args.get('status', 'all')
    conn = get_db_connection()
    query = "SELECT * FROM club_registration_requests WHERE 1=1"
    params = []
    if status_filter != 'all':
        query += " AND status = ?"
        params.append(status_filter)
    query += " ORDER BY CASE WHEN status = 'Pending' THEN 0 ELSE 1 END, created_at DESC"
    requests_list = conn.execute(query, params).fetchall()
    conn.close()
    return render_template('faculty_club_requests.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='club_requests',
                           requests_list=requests_list, status_filter=status_filter)


@app.route('/admin/club-requests/<int:req_id>/action', methods=['POST'])
@admin_required
def admin_club_request_action(req_id):
    admin, _ = get_current_faculty_admin()
    action = request.form.get('action') # Approve, Reject, Info Requested
    review_notes = request.form.get('review_notes', '').strip()

    conn = get_db_connection()
    req = conn.execute("SELECT * FROM club_registration_requests WHERE id = ?", (req_id,)).fetchone()
    if not req:
        conn.close()
        flash("Registration request not found.", "danger")
        return redirect(url_for('admin_club_requests'))

    if action == 'Approve':
        # Prevent duplicate club creation
        dup = conn.execute("SELECT id FROM clubs WHERE LOWER(name) = LOWER(?)", (req['proposed_club_name'],)).fetchone()
        if dup:
            conn.close()
            flash(f"Cannot approve: A club named '{req['proposed_club_name']}' already exists.", "warning")
            return redirect(url_for('admin_club_requests'))

        try:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO clubs (name, category, description, objectives, activities, logo_path, image_url,
                                   faculty_coordinator, student_coordinator, email, contact_phone,
                                   meeting_schedule, established_year, verification_status, approved_by, accepting_registrations)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Weekly Meetings', '2026', 'Verified Active', ?, 1)
            """, (req['proposed_club_name'], req['category'], req['description'],
                  req['objectives'] if 'objectives' in req.keys() else '',
                  req['activities'] if 'activities' in req.keys() else '',
                  req['logo_path'] if 'logo_path' in req.keys() else None,
                  ('/' + req['logo_path']) if ('logo_path' in req.keys() and req['logo_path']) else None,
                  req['proposed_faculty_incharge'], req['proposed_president_name'],
                  req['faculty_email'] or req['applicant_email'],
                  req['contact_details'] if 'contact_details' in req.keys() else '', admin['id']))
            new_club_id = cur.lastrowid

            # Create volunteer group row for approved club
            conn.execute("INSERT OR IGNORE INTO club_volunteer_groups (club_id, group_title) VALUES (?, ?)",
                         (new_club_id, f"{req['proposed_club_name']} Volunteer Group"))

            # Link proposing President if present
            if 'president_admin_id' in req.keys() and req['president_admin_id']:
                conn.execute("UPDATE admins SET assigned_club_id = COALESCE(NULLIF(assigned_club_id, 0), ?) WHERE id = ?",
                             (new_club_id, req['president_admin_id']))
                conn.execute("""
                    INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                    VALUES (?, ?, 'Club Creation Approved!', ?, 'success', '/president/dashboard')
                """, (req['president_admin_id'], new_club_id,
                      f"Faculty Admin approved your new club '{req['proposed_club_name']}'. It is now live for students."))

            conn.execute("""
                UPDATE club_registration_requests
                SET status = 'Approved', review_notes = ?, reviewed_by_admin_id = ?, reviewed_at = CURRENT_TIMESTAMP, created_club_id = ?
                WHERE id = ?
            """, (review_notes or 'Approved by Faculty Admin', admin['id'], new_club_id, req_id))

            if req['applicant_student_id']:
                conn.execute("""
                    INSERT INTO notifications (student_id, club_id, title, message, type, link)
                    VALUES (?, ?, 'Club Registration Approved!', ?, 'success', '/clubs')
                """, (req['applicant_student_id'], new_club_id,
                      f"Congratulations! Your proposed club '{req['proposed_club_name']}' has been officially approved by Faculty Admin."))

            log_faculty_audit(conn, admin, 'Club Approved', f"Approved club registration request '{req['proposed_club_name']}' -> Created Club #{new_club_id}",
                              related_club_id=new_club_id, prev_val='Pending', new_val='Approved')
            conn.commit()
            ensure_club_authorities(conn)
            flash(f"Club '{req['proposed_club_name']}' approved and activated in the directory!", "success")
        except Exception as e:
            conn.rollback()
            flash(f"Approval failed: {e}", "danger")
    elif action == 'Reject':
        conn.execute("""
            UPDATE club_registration_requests
            SET status = 'Rejected', review_notes = ?, reviewed_by_admin_id = ?, reviewed_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (review_notes or 'Declined after institutional review', admin['id'], req_id))
        if req['applicant_student_id']:
            conn.execute("""
                INSERT INTO notifications (student_id, title, message, type)
                VALUES (?, 'Club Registration Update', ?, 'warning')
            """, (req['applicant_student_id'], f"Your proposal for '{req['proposed_club_name']}' was declined. Notes: {review_notes}"))
        log_faculty_audit(conn, admin, 'Club Rejected', f"Rejected club proposal '{req['proposed_club_name']}'", prev_val='Pending', new_val='Rejected')
        conn.commit()
        flash(f"Club proposal '{req['proposed_club_name']}' rejected.", "info")
    elif action == 'Info Requested':
        conn.execute("""
            UPDATE club_registration_requests
            SET status = 'Info Requested', review_notes = ?, reviewed_by_admin_id = ?, reviewed_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (review_notes, admin['id'], req_id))
        if req['applicant_student_id']:
            conn.execute("""
                INSERT INTO notifications (student_id, title, message, type)
                VALUES (?, 'Club Proposal - Info Requested', ?, 'info')
            """, (req['applicant_student_id'], f"Faculty Admin requested additional info for '{req['proposed_club_name']}': {review_notes}"))
        conn.commit()
        flash("Additional information request sent to applicant.", "info")

    conn.close()
    return redirect(url_for('admin_club_requests'))


# --- 7. CLUB PRESIDENT APPOINTMENT CENTER ---
@app.route('/admin/presidents')
@admin_required
def admin_presidents():
    admin, unread_notif_count = get_current_faculty_admin()
    search_q = request.args.get('q', '').strip()
    conn = get_db_connection()

    clubs = conn.execute("SELECT id, name, category FROM clubs ORDER BY name ASC").fetchall()
    presidents = conn.execute("""
        SELECT a.*, c.name as club_name
        FROM admins a LEFT JOIN clubs c ON a.assigned_club_id = c.id
        WHERE a.role = 'Club President'
        ORDER BY CASE WHEN a.status = 'Active' THEN 0 ELSE 1 END, c.name ASC
    """).fetchall()

    president_apps = conn.execute("""
        SELECT pa.*, c.name as club_name
        FROM president_applications pa LEFT JOIN clubs c ON pa.club_id = c.id
        ORDER BY pa.applied_at DESC
    """).fetchall()

    query = """
        SELECT s.*,
               (SELECT GROUP_CONCAT(c.name, ', ') FROM club_registrations cr JOIN clubs c ON cr.club_id = c.id WHERE cr.student_id = s.id AND cr.status IN ('Selected', 'Approved', 'Active')) as memberships,
               (SELECT role FROM admins a WHERE (a.student_id = s.id OR LOWER(a.email) = LOWER(s.email)) AND a.status = 'Active' LIMIT 1) as active_leader_role
        FROM students s WHERE 1=1
    """
    params = []
    if search_q:
        query += " AND (s.name LIKE ? OR s.roll_no LIKE ? OR s.department LIKE ? OR s.skills LIKE ?)"
        w = f"%{search_q}%"
        params.extend([w, w, w, w])
    query += " ORDER BY s.name ASC"
    candidates = conn.execute(query, params).fetchall()
    status_filter = request.args.get('status', 'All').strip()
    fq = """
        SELECT va.*, s.name as student_name, s.roll_no, s.email as student_email, s.department as student_dept,
               s.year as student_year, s.profile_picture as student_photo,
               COALESCE(NULLIF(va.resume_path, ''), s.resume_url) as effective_resume_path,
               c.name as club_name
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        WHERE COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') = 'President'
    """
    fparams = []
    if status_filter and status_filter != 'All':
        if status_filter == 'Pending':
            fq += " AND va.status IN ('Pending', 'Submitted', 'Under Review')"
        elif status_filter in ('Accepted', 'Shortlisted'):
            fq += " AND va.status IN ('Accepted', 'Shortlisted')"
        else:
            fq += " AND va.status = ?"
            fparams.append(status_filter)
    fq += " ORDER BY va.applied_at DESC"
    fourth_year_apps = conn.execute(fq, fparams).fetchall()
    conn.close()

    return render_template('faculty_presidents.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='presidents',
                           clubs=clubs, presidents=presidents, president_apps=president_apps,
                           candidates=candidates, fourth_year_apps=fourth_year_apps,
                           search_q=search_q, status_filter=status_filter)


@app.route('/faculty-admin/appoint-president', methods=['POST'])
@app.route('/admin/presidents/appoint', methods=['POST'])
@admin_required
def appoint_president():
    """Faculty Admin appoints or replaces a Club President (transactional, single active per club)."""
    admin, _ = get_current_faculty_admin()
    club_id = request.form.get('club_id', type=int)
    student_id = request.form.get('student_id')
    custom_name = request.form.get('custom_name', '').strip()
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '').strip()
    academic_year = request.form.get('academic_year', '2026-2027').strip()
    duration = request.form.get('duration', '1 Academic Year').strip()
    notes = request.form.get('notes', '').strip()

    if not club_id or not username:
        flash("Club selection and login username are mandatory.", "danger")
        return redirect(request.referrer or url_for('admin_presidents'))

    conn = get_db_connection()
    club = conn.execute("SELECT * FROM clubs WHERE id = ?", (club_id,)).fetchone()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone() if student_id else None

    if not club:
        conn.close()
        flash("Selected club not found.", "danger")
        return redirect(url_for('admin_presidents'))

    if student:
        dup = conn.execute("""
            SELECT role, assigned_club_id FROM admins
            WHERE status = 'Active' AND (student_id = ? OR LOWER(email) = LOWER(?))
              AND role IN ('Club President', 'Club Secretary', 'Club Coordinator', 'Coordinator')
        """, (student['id'], student['email'])).fetchone()
        if dup:
            conn.close()
            flash(f"Duplicate Appointment Prevented: {student['name']} already holds an active role ({dup['role']}).", "warning")
            return redirect(url_for('admin_presidents'))

    existing_user = conn.execute("SELECT id, email FROM admins WHERE username = ?", (username,)).fetchone()
    if existing_user and student and existing_user['email'] != student['email']:
        conn.close()
        flash(f"Username '{username}' already exists for another user. Choose a unique username.", "warning")
        return redirect(url_for('admin_presidents'))

    full_name = student['name'] if student else (custom_name or 'Club President')
    email = student['email'] if student else f"president.club{club_id}@vit.edu"
    hashed_pwd = generate_password_hash(password if password else 'president123')

    try:
        prev_pres = conn.execute("""
            SELECT * FROM admins
            WHERE status = 'Active' AND role IN ('Club President', 'President')
              AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'President'))
        """, (club_id, club_id)).fetchall()
        for pp in prev_pres:
            conn.execute("DELETE FROM authority_club_assignments WHERE admin_id = ? AND club_id = ? AND role = 'President'", (pp['id'], club_id))
            rem = conn.execute("SELECT club_id FROM authority_club_assignments WHERE admin_id = ? ORDER BY is_primary DESC, club_id ASC", (pp['id'],)).fetchall()
            if rem:
                if pp['assigned_club_id'] == club_id:
                    conn.execute("UPDATE admins SET assigned_club_id = ? WHERE id = ?", (rem[0]['club_id'], pp['id']))
            else:
                conn.execute("UPDATE admins SET status = 'Inactive' WHERE id = ?", (pp['id'],))
                conn.execute("UPDATE leadership_appointments SET status = 'Replaced', ended_at = CURRENT_TIMESTAMP WHERE admin_id = ? AND status = 'Active'", (pp['id'],))
            conn.execute("INSERT INTO notifications (admin_id, student_id, club_id, title, message, type) VALUES (?, ?, ?, 'Presidential Term Completed', ?, 'info')",
                         (pp['id'], pp['student_id'], club_id, f"Your term as President of {club['name']} has concluded."))

        if existing_user:
            conn.execute("""
                UPDATE admins SET
                    password = ?, full_name = ?, email = ?, role = 'Club President',
                    assigned_club_id = ?, status = 'Active', appointed_by = ?, student_id = ?,
                    department = ?, academic_year = ?, roll_no = ?, phone = ?,
                    responsibility = ?, appointed_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (hashed_pwd, full_name, email, club_id, admin['id'], student['id'] if student else None,
                  student['department'] if student else 'Computer Engineering',
                  student['year'] if student else academic_year,
                  student['roll_no'] if student else '-', student['phone'] if student else '-',
                  f"Club President ({duration})", existing_user['id']))
            new_pres_id = existing_user['id']
        else:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO admins (
                    username, password, full_name, email, role, assigned_club_id, status, appointed_by,
                    student_id, department, academic_year, roll_no, phone, responsibility, appointed_at
                ) VALUES (?, ?, ?, ?, 'Club President', ?, 'Active', ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """, (username, hashed_pwd, full_name, email, club_id, admin['id'], student['id'] if student else None,
                  student['department'] if student else 'Computer Engineering',
                  student['year'] if student else academic_year,
                  student['roll_no'] if student else '-', student['phone'] if student else '-',
                  f"Club President ({duration})"))
            new_pres_id = cur.lastrowid

        conn.execute("""
            INSERT OR IGNORE INTO authority_club_assignments (admin_id, club_id, role, is_primary)
            VALUES (?, ?, 'President', 1)
        """, (new_pres_id, club_id))

        conn.execute("""
            INSERT INTO leadership_appointments (
                club_id, admin_id, student_id, member_name, email, department, academic_year, roll_no,
                role, responsibility, appointed_by, status, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Club President', ?, ?, 'Active', ?)
        """, (club_id, new_pres_id, student['id'] if student else None, full_name, email,
              student['department'] if student else 'Computer Engineering', academic_year,
              student['roll_no'] if student else '-', f"Club President ({duration})", admin['id'],
              notes or f"Appointed by Faculty Admin ({duration})"))

        conn.execute("UPDATE clubs SET student_coordinator = ? WHERE id = ?", (full_name, club_id))

        conn.execute("""
            INSERT INTO notifications (admin_id, student_id, club_id, title, message, type, link)
            VALUES (?, ?, ?, 'Appointed as Club President!', ?, 'success', '/president/dashboard')
        """, (new_pres_id, student['id'] if student else None, club_id,
              f"Congratulations {full_name}! Faculty Admin appointed you as President of {club['name']}. Login username: {username}"))

        prev_names = ", ".join(p['full_name'] for p in prev_pres) if prev_pres else "Vacant"
        log_faculty_audit(conn, admin, 'President Appointed', f"Appointed {full_name} ({username}) as Club President for {club['name']}",
                          related_club_id=club_id, prev_val=prev_names, new_val=full_name)
        conn.commit()
        flash(f"Success! {full_name} officially appointed as President of {club['name']}.", "success")
    except Exception as e:
        conn.rollback()
        flash(f"Appointment failed: {e}", "danger")
    finally:
        conn.close()
    return redirect(url_for('admin_presidents'))


# --- 8. INSTITUTION-WIDE LEADERSHIP MANAGEMENT ---
@app.route('/admin/leadership')
@admin_required
def admin_leadership():
    admin, unread_notif_count = get_current_faculty_admin()
    club_filter = request.args.get('club_id', 'all')
    role_filter = request.args.get('role', 'all')
    status_filter = request.args.get('status', 'all')

    conn = get_db_connection()
    clubs = conn.execute("SELECT id, name FROM clubs ORDER BY name").fetchall()
    query = """
        SELECT la.*, c.name as club_name
        FROM leadership_appointments la
        LEFT JOIN clubs c ON la.club_id = c.id
        WHERE 1=1
    """
    params = []
    if club_filter != 'all':
        query += " AND la.club_id = ?"
        params.append(int(club_filter))
    if role_filter != 'all':
        query += " AND la.role = ?"
        params.append(role_filter)
    if status_filter != 'all':
        query += " AND la.status = ?"
        params.append(status_filter)
    query += " ORDER BY CASE WHEN la.status = 'Active' THEN 0 ELSE 1 END, la.appointed_at DESC"
    appointments = conn.execute(query, params).fetchall()
    pending_coord_approvals = conn.execute("""
        SELECT ca.*, c.name as club_name, cv.role_title
        FROM coordinator_applications ca
        JOIN clubs c ON ca.club_id = c.id
        JOIN coordinator_vacancies cv ON ca.vacancy_id = cv.id
        WHERE ca.status = 'Pending Faculty Approval'
        ORDER BY ca.applied_at DESC
    """).fetchall()
    conn.close()

    return render_template('faculty_leadership.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='leadership',
                           appointments=appointments, clubs=clubs,
                           pending_coord_approvals=pending_coord_approvals,
                           club_filter=club_filter, role_filter=role_filter, status_filter=status_filter)


@app.route('/admin/coordinator-applications/<int:app_id>/authorize', methods=['POST'])
@admin_required
def admin_authorize_coordinator(app_id):
    """Faculty Admin authorized activation for Secretary-selected Coordinator candidates."""
    admin, _ = get_current_faculty_admin()
    action = request.form.get('action', 'approve').strip()
    username_input = request.form.get('username', '').strip()
    password_input = request.form.get('password', 'coord123').strip() or 'coord123'

    conn = get_db_connection()
    ca = conn.execute("""
        SELECT ca.*, c.name as club_name
        FROM coordinator_applications ca
        JOIN clubs c ON ca.club_id = c.id
        WHERE ca.id = ?
    """, (app_id,)).fetchone()
    if not ca:
        conn.close()
        flash("Coordinator application not found.", "danger")
        return redirect(url_for('admin_leadership'))

    if action == 'approve':
        base_uname = username_input or f"coord_{re.sub(r'[^a-z0-9]', '', ca['applicant_name'].lower())[:8]}_{ca['club_id']}"
        existing_u = conn.execute("SELECT id, username FROM admins WHERE email = ? OR username = ?", (ca['applicant_email'], base_uname)).fetchone()
        if existing_u:
            new_admin_id = existing_u['id']
            assigned_uname = existing_u['username']
            conn.execute("""
                UPDATE admins SET role = 'Club Coordinator', assigned_club_id = ?, status = 'Active',
                appointed_by = ?, appointed_at = CURRENT_TIMESTAMP, password = ?
                WHERE id = ?
            """, (ca['club_id'], admin['id'], generate_password_hash(password_input), new_admin_id))
        else:
            assigned_uname = base_uname
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO admins (username, password, full_name, email, role, assigned_club_id,
                                    appointed_by, status, student_id, phone, department, academic_year, roll_no)
                VALUES (?, ?, ?, ?, 'Club Coordinator', ?, ?, 'Active', ?, ?, ?, ?, ?)
            """, (assigned_uname, generate_password_hash(password_input),
                  f"{ca['applicant_name']} (Coordinator, {ca['club_name']})",
                  ca['applicant_email'], ca['club_id'], admin['id'], ca['student_id'],
                  ca['phone'], ca['branch'], ca['year'], ca['prn_number']))
            new_admin_id = cur.lastrowid

        conn.execute("""
            INSERT OR IGNORE INTO authority_club_assignments (admin_id, club_id, role, is_primary)
            VALUES (?, ?, 'Coordinator', 1)
        """, (new_admin_id, ca['club_id']))
        conn.execute("""
            UPDATE coordinator_applications
            SET status = 'Approved & Appointed', appointed_admin_id = ?, remarks = COALESCE(remarks, '') || ' [Authorized by Faculty Admin]'
            WHERE id = ?
        """, (new_admin_id, app_id))
        conn.execute("""
            UPDATE leadership_appointments
            SET status = 'Active', admin_id = ?, appointed_by = ?, appointed_at = CURRENT_TIMESTAMP
            WHERE club_id = ? AND email = ? AND role = 'Club Coordinator'
        """, (new_admin_id, admin['id'], ca['club_id'], ca['applicant_email']))
        conn.execute("""
            UPDATE club_volunteer_groups SET coordinator_id = COALESCE(coordinator_id, ?) WHERE club_id = ?
        """, (new_admin_id, ca['club_id']))

        if ca['student_id']:
            conn.execute("""
                INSERT INTO notifications (student_id, club_id, title, message, type, link)
                VALUES (?, ?, 'Coordinator Role Authorized!', ?, 'success', '/unified-login')
            """, (ca['student_id'], ca['club_id'],
                  f"Faculty Admin authorized your Club Coordinator role for {ca['club_name']}. Login username: {assigned_uname}"))
        # Notify club Secretary
        for sec in conn.execute("SELECT secretary_id FROM secretary_club_assignments WHERE club_id = ?", (ca['club_id'],)).fetchall():
            conn.execute("""
                INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                VALUES (?, ?, 'Coordinator Authorized', ?, 'success', '/secretary/coordinators')
            """, (sec['secretary_id'], ca['club_id'],
                  f"{ca['applicant_name']} has been authorized and activated as Club Coordinator for {ca['club_name']} (Username: {assigned_uname})."))
        log_faculty_audit(conn, admin, 'Coordinator Role Authorized',
                          f"Authorized {ca['applicant_name']} as Club Coordinator for {ca['club_name']} (username: {assigned_uname})",
                          related_club_id=ca['club_id'])
        conn.commit()
        flash(f"Authorized {ca['applicant_name']} as Club Coordinator for {ca['club_name']} (Username: {assigned_uname})!", "success")
    else:
        conn.execute("UPDATE coordinator_applications SET status = 'Rejected' WHERE id = ?", (app_id,))
        conn.execute("UPDATE leadership_appointments SET status = 'Rejected' WHERE club_id = ? AND email = ? AND role = 'Club Coordinator'",
                     (ca['club_id'], ca['applicant_email']))
        conn.commit()
        flash(f"Rejected coordinator authorization for {ca['applicant_name']}.", "warning")

    conn.close()
    return redirect(url_for('admin_leadership'))


@app.route('/admin/leadership/<int:appt_id>/status', methods=['POST'])
@admin_required
def admin_leadership_status(appt_id):
    admin, _ = get_current_faculty_admin()
    new_status = request.form.get('status', 'Suspended') # Suspended or Active
    conn = get_db_connection()
    appt = conn.execute("SELECT * FROM leadership_appointments WHERE id = ?", (appt_id,)).fetchone()
    if not appt:
        conn.close()
        flash("Leadership appointment record not found.", "danger")
        return redirect(url_for('admin_leadership'))

    prev_status = appt['status']
    conn.execute("UPDATE leadership_appointments SET status = ? WHERE id = ?", (new_status, appt_id))
    if appt['admin_id']:
        adm_status = 'Active' if new_status == 'Active' else 'Inactive'
        conn.execute("UPDATE admins SET status = ? WHERE id = ?", (adm_status, appt['admin_id']))
        conn.execute("INSERT INTO notifications (admin_id, student_id, club_id, title, message, type) VALUES (?, ?, ?, 'Leadership Access Update', ?, ?)",
                     (appt['admin_id'], appt['student_id'], appt['club_id'],
                      f"Faculty Admin updated your leadership access ({appt['role']}) to '{new_status}'.",
                      'success' if new_status == 'Active' else 'warning'))

    log_faculty_audit(conn, admin, 'Leadership Status Changed', f"{appt['member_name']} ({appt['role']}) changed from {prev_status} to {new_status}",
                      related_club_id=appt['club_id'], prev_val=prev_status, new_val=new_status)
    conn.commit()
    conn.close()
    flash(f"Leadership access for {appt['member_name']} set to '{new_status}'.", "info")
    return redirect(url_for('admin_leadership'))


# --- 9. STUDENT MANAGEMENT ---
@app.route('/admin/students')
@admin_required
def admin_students():
    admin, unread_notif_count = get_current_faculty_admin()
    search_q = request.args.get('q', '').strip()
    dept_filter = request.args.get('department', 'all')
    year_filter = request.args.get('year', 'all')
    status_filter = request.args.get('status', 'all')
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 15

    conn = get_db_connection()
    query = """
        SELECT s.*,
               (SELECT COUNT(*) FROM club_registrations cr WHERE cr.student_id = s.id AND cr.status IN ('Selected', 'Approved', 'Active')) as club_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.student_id = s.id) as app_count,
               (SELECT GROUP_CONCAT(c.name, ', ') FROM club_registrations cr JOIN clubs c ON cr.club_id = c.id WHERE cr.student_id = s.id AND cr.status IN ('Selected', 'Approved', 'Active')) as joined_clubs,
               (SELECT file_path FROM student_resumes sr WHERE sr.student_id = s.id ORDER BY sr.is_primary DESC LIMIT 1) as primary_resume_path
        FROM students s WHERE 1=1
    """
    params = []
    if search_q:
        query += " AND (s.name LIKE ? OR s.roll_no LIKE ? OR s.email LIKE ?)"
        w = f"%{search_q}%"
        params.extend([w, w, w])
    if dept_filter != 'all':
        query += " AND s.department = ?"
        params.append(dept_filter)
    if year_filter != 'all':
        query += " AND s.year = ?"
        params.append(year_filter)
    if status_filter != 'all':
        query += " AND COALESCE(s.account_status, 'Active') = ?"
        params.append(status_filter)

    query += " ORDER BY s.id DESC"
    all_students = conn.execute(query, params).fetchall()
    total_count = len(all_students)
    total_pages = max(1, (total_count + per_page - 1) // per_page)
    students_page = all_students[(page - 1) * per_page : page * per_page]

    departments = [r['department'] for r in conn.execute("SELECT DISTINCT department FROM students WHERE department IS NOT NULL ORDER BY department").fetchall()]
    years = [r['year'] for r in conn.execute("SELECT DISTINCT year FROM students WHERE year IS NOT NULL ORDER BY year").fetchall()]
    conn.close()

    return render_template('faculty_students.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='students',
                           students=students_page, total_count=total_count, page=page, total_pages=total_pages,
                           departments=departments, years=years,
                           search_q=search_q, dept_filter=dept_filter, year_filter=year_filter, status_filter=status_filter)


@app.route('/admin/students/<int:student_id>/toggle-status', methods=['POST'])
@admin_required
def admin_toggle_student_status(student_id):
    admin, _ = get_current_faculty_admin()
    conn = get_db_connection()
    stud = conn.execute("SELECT id, name, account_status FROM students WHERE id = ?", (student_id,)).fetchone()
    if not stud:
        conn.close()
        flash("Student not found.", "danger")
        return redirect(url_for('admin_students'))

    prev = stud['account_status'] or 'Active'
    nxt = 'Suspended' if prev == 'Active' else 'Active'
    conn.execute("UPDATE students SET account_status = ? WHERE id = ?", (nxt, student_id))
    log_faculty_audit(conn, admin, 'User Account Suspended' if nxt == 'Suspended' else 'User Account Activated',
                      f"Changed student account status for {stud['name']} from {prev} to {nxt}", prev_val=prev, new_val=nxt)
    conn.commit()
    conn.close()
    flash(f"Student account for {stud['name']} set to {nxt}.", "info")
    return redirect(url_for('admin_students'))


# --- 10. FACULTY MANAGEMENT ---
@app.route('/admin/faculty')
@admin_required
def admin_faculty():
    admin, unread_notif_count = get_current_faculty_admin()
    if not os.path.exists(os.path.join(app.root_path, 'templates', 'faculty_management.html')):
        flash("Faculty Management view template was not created due to file permission restriction.", "info")
        return redirect(url_for('admin_dashboard'))
    conn = get_db_connection()
    faculty_list = conn.execute("SELECT * FROM faculty_members ORDER BY full_name ASC").fetchall()
    clubs = conn.execute("SELECT id, name, faculty_coordinator, faculty_record_id FROM clubs ORDER BY name ASC").fetchall()
    conn.close()
    return render_template('faculty_management.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='faculty',
                           faculty_list=faculty_list, clubs=clubs)


@app.route('/admin/faculty/create', methods=['POST'])
@admin_required
def admin_create_faculty():
    admin, _ = get_current_faculty_admin()
    code = request.form.get('faculty_code', '').strip()
    name = request.form.get('full_name', '').strip()
    dept = request.form.get('department', '').strip()
    desig = request.form.get('designation', 'Faculty Advisor').strip()
    email = request.form.get('email', '').strip()
    phone = request.form.get('phone', '').strip()

    if not code or not name or not email:
        flash("Faculty Code, Name, and Email are mandatory.", "danger")
        return redirect(url_for('admin_faculty'))

    conn = get_db_connection()
    try:
        conn.execute("""
            INSERT INTO faculty_members (faculty_code, full_name, department, designation, email, phone, status)
            VALUES (?, ?, ?, ?, ?, ?, 'Active')
        """, (code, name, dept, desig, email, phone))
        log_faculty_audit(conn, admin, 'Faculty Added', f"Registered faculty member {name} ({code}, {dept})")
        conn.commit()
        flash(f"Faculty member '{name}' added successfully!", "success")
    except Exception as e:
        flash(f"Could not add faculty: {e}", "danger")
    finally:
        conn.close()
    return redirect(url_for('admin_faculty'))


@app.route('/admin/faculty/assign-club', methods=['POST'])
@admin_required
def admin_assign_faculty_to_club():
    admin, _ = get_current_faculty_admin()
    faculty_id = request.form.get('faculty_id', type=int)
    club_id = request.form.get('club_id', type=int)

    conn = get_db_connection()
    fac = conn.execute("SELECT * FROM faculty_members WHERE id = ?", (faculty_id,)).fetchone()
    club = conn.execute("SELECT * FROM clubs WHERE id = ?", (club_id,)).fetchone()
    if not fac or not club:
        conn.close()
        flash("Invalid faculty or club selection.", "danger")
        return redirect(url_for('admin_faculty'))

    prev = club['faculty_coordinator']
    new_label = f"{fac['full_name']} ({fac['department']})"
    conn.execute("UPDATE clubs SET faculty_coordinator = ?, faculty_phone = ?, faculty_record_id = ? WHERE id = ?",
                 (new_label, fac['phone'], fac['id'], club_id))
    log_faculty_audit(conn, admin, 'Faculty Assigned', f"Assigned {new_label} as Faculty In-charge for {club['name']}",
                      related_club_id=club_id, prev_val=prev, new_val=new_label)
    conn.commit()
    conn.close()
    flash(f"{fac['full_name']} assigned as Faculty In-charge for {club['name']}!", "success")
    return redirect(url_for('admin_faculty'))


@app.route('/admin/faculty/<int:fac_id>/toggle', methods=['POST'])
@admin_required
def admin_toggle_faculty(fac_id):
    admin, _ = get_current_faculty_admin()
    conn = get_db_connection()
    fac = conn.execute("SELECT * FROM faculty_members WHERE id = ?", (fac_id,)).fetchone()
    if fac:
        nxt = 'Inactive' if fac['status'] == 'Active' else 'Active'
        conn.execute("UPDATE faculty_members SET status = ? WHERE id = ?", (nxt, fac_id))
        log_faculty_audit(conn, admin, 'Faculty Status Updated', f"Set {fac['full_name']} status to {nxt}", prev_val=fac['status'], new_val=nxt)
        conn.commit()
        flash(f"{fac['full_name']} is now {nxt}.", "info")
    conn.close()
    return redirect(url_for('admin_faculty'))


# --- 11. MEMBERSHIP MANAGEMENT ---
@app.route('/admin/memberships')
@admin_required
def admin_memberships():
    admin, unread_notif_count = get_current_faculty_admin()
    club_filter = request.args.get('club_id', 'all')
    status_filter = request.args.get('status', 'all')
    search_q = request.args.get('q', '').strip()

    conn = get_db_connection()
    clubs = conn.execute("SELECT id, name FROM clubs ORDER BY name").fetchall()
    query = """
        SELECT cr.*, s.name as student_name, s.roll_no, s.department, s.year, c.name as club_name
        FROM club_registrations cr
        JOIN students s ON cr.student_id = s.id
        JOIN clubs c ON cr.club_id = c.id
        WHERE 1=1
    """
    params = []
    if club_filter != 'all':
        query += " AND cr.club_id = ?"
        params.append(int(club_filter))
    if status_filter != 'all':
        query += " AND cr.status = ?"
        params.append(status_filter)
    if search_q:
        query += " AND (s.name LIKE ? OR s.roll_no LIKE ? OR c.name LIKE ?)"
        w = f"%{search_q}%"
        params.extend([w, w, w])
    query += " ORDER BY cr.registered_at DESC"
    memberships = conn.execute(query, params).fetchall()
    conn.close()

    return render_template('faculty_memberships.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='memberships',
                           memberships=memberships, clubs=clubs,
                           club_filter=club_filter, status_filter=status_filter, search_q=search_q)


@app.route('/admin/memberships/<int:reg_id>/status', methods=['POST'])
@admin_required
def admin_membership_status(reg_id):
    admin, _ = get_current_faculty_admin()
    new_status = request.form.get('status', 'Selected')
    conn = get_db_connection()
    reg = conn.execute("SELECT cr.*, s.name as sname FROM club_registrations cr JOIN students s ON cr.student_id = s.id WHERE cr.id = ?", (reg_id,)).fetchone()
    if reg:
        conn.execute("UPDATE club_registrations SET status = ? WHERE id = ?", (new_status, reg_id))
        log_faculty_audit(conn, admin, 'Membership Status Updated', f"Updated membership #{reg_id} ({reg['sname']}) to {new_status}",
                          related_club_id=reg['club_id'], prev_val=reg['status'], new_val=new_status)
        conn.commit()
        flash(f"Membership updated to {new_status}.", "info")
    conn.close()
    return redirect(url_for('admin_memberships'))


@app.route('/admin/memberships/export-csv')
@admin_required
def admin_export_memberships_csv():
    conn = get_db_connection()
    rows = conn.execute("""
        SELECT s.name, s.roll_no, s.department, c.name as club_name, cr.membership_role, cr.membership_number, cr.registered_at, cr.status
        FROM club_registrations cr JOIN students s ON cr.student_id = s.id JOIN clubs c ON cr.club_id = c.id
        ORDER BY c.name, s.name
    """).fetchall()
    conn.close()
    import csv, io
    from flask import Response
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(['Student Name', 'PRN', 'Department', 'Club Name', 'Membership Type', 'Membership ID', 'Applied Date', 'Status'])
    for r in rows:
        w.writerow([r['name'], r['roll_no'], r['department'], r['club_name'], r['membership_role'] or 'Member', r['membership_number'] or '-', r['registered_at'], r['status']])
    return Response(out.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment;filename=institutional_memberships.csv'})


# --- 12. RECRUITMENT MONITORING CENTER ---
@app.route('/admin/recruitment')
@app.route('/admin/applications')
@admin_required
def admin_recruitment():
    """Application Management: All applications across Volunteer, Coordinator, Secretary & President with filters."""
    admin, unread_notif_count = get_current_faculty_admin()
    club_filter = request.args.get('club_id', 'all')
    pos_filter = request.args.get('position', 'all')
    status_filter = request.args.get('status', 'all')
    year_filter = request.args.get('year', 'all')
    date_filter = request.args.get('date', '').strip()

    conn = get_db_connection()
    clubs = conn.execute("SELECT id, name FROM clubs ORDER BY name").fetchall()
    q = """
        SELECT va.*, s.name as student_name, s.roll_no, s.email as student_email,
               s.department as student_dept, s.year as student_year,
               c.name as club_name, COALESCE(vp.title, va.preferred_position, va.applied_position) as position_title
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE 1=1
    """
    params = []
    if club_filter != 'all':
        q += " AND va.club_id = ?"
        params.append(int(club_filter))
    if pos_filter != 'all':
        q += " AND COALESCE(va.applied_position, 'Volunteer') = ?"
        params.append(pos_filter)
    if status_filter != 'all':
        q += " AND va.status = ?"
        params.append(status_filter)
    if year_filter != 'all':
        q += " AND COALESCE(va.student_year_normalized, s.year) LIKE ?"
        params.append(f"%{year_filter}%")
    if date_filter:
        q += " AND DATE(va.applied_at) = ?"
        params.append(date_filter)
    q += " ORDER BY va.applied_at DESC LIMIT 200"
    applications = conn.execute(q, params).fetchall()

    club_requests = conn.execute("SELECT * FROM club_registration_requests ORDER BY created_at DESC LIMIT 25").fetchall()
    event_requests = conn.execute("SELECT e.*, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id ORDER BY e.created_at DESC LIMIT 25").fetchall()
    conn.close()

    return render_template('faculty_recruitment.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='applications',
                           applications=applications, club_requests=club_requests, event_requests=event_requests,
                           clubs=clubs, club_filter=club_filter, pos_filter=pos_filter,
                           status_filter=status_filter, year_filter=year_filter, date_filter=date_filter)


@app.route('/admin/requirements')
@admin_required
def admin_requirements():
    """Faculty Admin Centralized Requirement Approval (reviews President / Club / Forwarded requirements)."""
    admin, unread_notif_count = get_current_faculty_admin()
    conn = get_db_connection()
    pending_reqs = conn.execute("""
        SELECT vp.*, c.name as club_name,
               COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Club Leadership') as creator_name
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE COALESCE(vp.approval_status, 'Approved') = 'Pending Approval'
          AND (COALESCE(vp.forwarded_to_role, '') = 'Faculty Admin' OR COALESCE(vp.position_type, '') = 'President')
        ORDER BY vp.created_at DESC
    """).fetchall()
    all_reqs = conn.execute("""
        SELECT vp.*, c.name as club_name,
               COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Club Leadership') as creator_name,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id) as applied_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status IN ('Accepted', 'Selected')) as accepted_count
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        ORDER BY vp.created_at DESC LIMIT 100
    """).fetchall()
    conn.close()
    return render_template('faculty_requirements.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='requirements',
                           pending_reqs=pending_reqs, all_reqs=all_reqs)


@app.route('/admin/requirements/<int:pos_id>/review', methods=['POST'])
@admin_required
def admin_review_requirement(pos_id):
    admin, _ = get_current_faculty_admin()
    decision = request.form.get('decision', '').strip()
    notes = request.form.get('review_notes', '').strip()
    conn = get_db_connection()
    vp = conn.execute("SELECT vp.*, c.name as club_name FROM volunteer_positions vp JOIN clubs c ON vp.club_id = c.id WHERE vp.id = ?", (pos_id,)).fetchone()
    if vp:
        if decision == 'Approve':
            conn.execute("""
                UPDATE volunteer_positions
                SET approval_status = 'Approved', status = 'Open', reviewed_by_admin_id = ?,
                    review_notes = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (admin['id'], notes or 'Approved by Faculty Admin', pos_id))
            if vp['published_by_admin_id']:
                conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'Requirement Approved!', ?, 'success', '/president/positions')",
                             (vp['published_by_admin_id'], vp['club_id'], f"Faculty Admin approved requirement '{vp['title']}' for {vp['club_name']}. It is now open for students."))
            for st in conn.execute("SELECT id FROM students").fetchall():
                conn.execute("INSERT INTO notifications (student_id, club_id, title, message, type, link) VALUES (?, ?, ?, ?, 'info', '/student/requirements')",
                             (st['id'], vp['club_id'], f"New {vp['position_type']} Opening: {vp['club_name']}", f"{vp['title']} is now accepting applications."))
            flash(f"Approved requirement '{vp['title']}' and published to Students!", "success")
        elif decision == 'Reject':
            conn.execute("""
                UPDATE volunteer_positions
                SET approval_status = 'Rejected', status = 'Closed', reviewed_by_admin_id = ?,
                    review_notes = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (admin['id'], notes or 'Rejected by Faculty Admin', pos_id))
            if vp['published_by_admin_id']:
                conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type) VALUES (?, ?, 'Requirement Declined', ?, 'warning')",
                             (vp['published_by_admin_id'], vp['club_id'], f"Faculty Admin declined requirement '{vp['title']}'. {notes}"))
            flash(f"Requirement '{vp['title']}' rejected.", "info")
        conn.commit()
    conn.close()
    return redirect(url_for('admin_requirements'))


@app.route('/admin/recruitment/<int:app_id>/override', methods=['POST'])
@admin_required
def admin_recruitment_override(app_id):
    """Exceptional audited administrative override of an application status."""
    admin, _ = get_current_faculty_admin()
    new_status = request.form.get('status')
    reason = request.form.get('reason', '').strip()
    if not reason:
        flash("Audit reason is mandatory for any administrative override.", "danger")
        return redirect(url_for('admin_recruitment'))

    conn = get_db_connection()
    va = conn.execute("SELECT * FROM volunteer_applications WHERE id = ?", (app_id,)).fetchone()
    if va:
        prev = va['status']
        conn.execute("UPDATE volunteer_applications SET status = ?, feedback = COALESCE(feedback, '') || ? WHERE id = ?",
                     (new_status, f" [Admin Override: {reason}]", app_id))
        log_faculty_audit(conn, admin, 'Administrative Override', f"Overrode application #{app_id} status from {prev} to {new_status}. Reason: {reason}",
                          related_club_id=va['club_id'], prev_val=prev, new_val=new_status)
        conn.commit()
        flash(f"Audited administrative override applied to application #{app_id}.", "warning")
    conn.close()
    return redirect(url_for('admin_recruitment'))


# --- 13. VOLUNTEER OPPORTUNITIES ---
@app.route('/admin/volunteer-opportunities')
@admin_required
def admin_volunteer_opportunities():
    admin, unread_notif_count = get_current_faculty_admin()
    club_filter = request.args.get('club_id', 'all')
    conn = get_db_connection()
    clubs = conn.execute("SELECT id, name FROM clubs ORDER BY name").fetchall()
    query = """
        SELECT vp.*, c.name as club_name, c.category, a.full_name as coordinator_name,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id) as app_count
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins a ON vp.coordinator_id = a.id
        WHERE 1=1
    """
    params = []
    if club_filter != 'all':
        query += " AND vp.club_id = ?"
        params.append(int(club_filter))
    query += " ORDER BY vp.created_at DESC"
    positions = conn.execute(query, params).fetchall()
    conn.close()
    return render_template('faculty_volunteer_opportunities.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='volunteer_opportunities',
                           positions=positions, clubs=clubs, club_filter=club_filter)


@app.route('/admin/volunteer-opportunities/<int:pos_id>/status', methods=['POST'])
@admin_required
def admin_volunteer_pos_status(pos_id):
    admin, _ = get_current_faculty_admin()
    new_status = request.form.get('status', 'Closed')
    conn = get_db_connection()
    pos = conn.execute("SELECT * FROM volunteer_positions WHERE id = ?", (pos_id,)).fetchone()
    if pos:
        conn.execute("UPDATE volunteer_positions SET status = ? WHERE id = ?", (new_status, pos_id))
        if pos['coordinator_id']:
            conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type) VALUES (?, ?, 'Volunteer Drive Update', ?, 'info')",
                         (pos['coordinator_id'], pos['club_id'], f"Faculty Admin set volunteer position '{pos['title']}' status to '{new_status}'."))
        log_faculty_audit(conn, admin, 'Volunteer Position Updated', f"Set '{pos['title']}' to {new_status}",
                          related_club_id=pos['club_id'], prev_val=pos['status'], new_val=new_status)
        conn.commit()
        flash(f"Position '{pos['title']}' updated to {new_status}.", "info")
    conn.close()
    return redirect(url_for('admin_volunteer_opportunities'))


# --- 14. INSTITUTION-WIDE EVENTS & ACTIVITIES ---
@app.route('/admin/events')
@admin_required
def admin_events():
    """Faculty Admin Event Management & Estimated Expense Approval."""
    admin, unread_notif_count = get_current_faculty_admin()
    club_filter = request.args.get('club_id', 'all')
    status_filter = request.args.get('status', 'all')
    conn = get_db_connection()
    clubs = conn.execute("SELECT id, name FROM clubs ORDER BY name").fetchall()
    query = """
        SELECT e.*, c.name as club_name
        FROM events e JOIN clubs c ON e.club_id = c.id
        WHERE 1=1
    """
    params = []
    if club_filter != 'all':
        query += " AND e.club_id = ?"
        params.append(int(club_filter))
    if status_filter != 'all':
        query += " AND COALESCE(e.faculty_status, e.status) = ?"
        params.append(status_filter)
    query += " ORDER BY CASE WHEN COALESCE(e.faculty_status, 'Pending Faculty Approval') = 'Pending Faculty Approval' THEN 0 ELSE 1 END, e.created_at DESC"
    raw_events = conn.execute(query, params).fetchall()
    events_list = []
    for ev in raw_events:
        d = dict(ev)
        d['expense_items'] = conn.execute("SELECT * FROM event_expenses WHERE event_id = ?", (ev['id'],)).fetchall()
        events_list.append(d)
    conn.close()
    return render_template('faculty_events.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='events',
                           events_list=events_list, clubs=clubs, club_filter=club_filter, status_filter=status_filter)


@app.route('/admin/events/<int:event_id>/review', methods=['POST'])
@admin_required
def admin_event_review(event_id):
    """Faculty Admin approves/rejects event, sets approved budget, sends remarks & instructions to President."""
    admin, _ = get_current_faculty_admin()
    decision = request.form.get('decision', 'Approve').strip()
    approved_budget = request.form.get('approved_budget', type=float)
    remarks = request.form.get('faculty_remarks', '').strip()
    instructions = request.form.get('faculty_instructions', '').strip()

    conn = get_db_connection()
    ev = conn.execute("SELECT e.*, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id WHERE e.id = ?", (event_id,)).fetchone()
    if not ev:
        conn.close()
        flash("Event not found.", "danger")
        return redirect(url_for('admin_events'))

    if decision == 'Approve':
        final_budget = approved_budget if approved_budget is not None else (ev['total_estimated_cost'] or 0)
        conn.execute("""
            UPDATE events
            SET faculty_status = 'Approved', status = 'Approved', president_approved = 1,
                approved_budget = ?, faculty_remarks = ?, faculty_instructions = ?
            WHERE id = ?
        """, (final_budget, remarks, instructions, event_id))
        # Auto-create volunteer position from approved event if none exists yet
        if (ev['volunteers_required'] or 0) > 0:
            existing_pos = conn.execute("SELECT id FROM volunteer_positions WHERE event_id = ?", (event_id,)).fetchone()
            if not existing_pos:
                coord_row = conn.execute("SELECT id FROM admins WHERE assigned_club_id = ? AND role IN ('Club Coordinator', 'Coordinator') AND status = 'Active' LIMIT 1", (ev['club_id'],)).fetchone()
                conn.execute("""
                    INSERT INTO volunteer_positions (
                        club_id, coordinator_id, event_id, created_by_secretary_id,
                        published_by_admin_id, published_by_role, position_type, eligibility,
                        recruitment_title, title, responsibilities, skills_required,
                        members_required, vacancies, required_campus, opening_date, deadline, status
                    ) VALUES (?, ?, ?, ?, ?, 'Faculty Admin', 'Volunteer', 'First Year', ?, ?, ?, ?, ?, ?, ?, date('now'), ?, 'Open')
                """, (ev['club_id'], coord_row['id'] if coord_row else None, event_id, ev['created_by_secretary_id'],
                      admin['id'], f"{ev['title']} Volunteers", f"{ev['title']} Volunteer",
                      ev['volunteer_responsibilities'] or ev['description'], ev['required_skills'] or 'Event Support',
                      ev['volunteers_required'], ev['volunteers_required'], ev['campus'] or 'VIT Bibwewadi', ev['registration_deadline']))

        # Send approved event & budget details to President, Secretary, Coordinator
        for a in conn.execute("SELECT id, role FROM admins WHERE assigned_club_id = ? AND status = 'Active'", (ev['club_id'],)).fetchall():
            conn.execute("""
                INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                VALUES (?, ?, 'Event & Budget Approved!', ?, 'success', ?)
            """, (a['id'], ev['club_id'],
                  f"Faculty Admin approved '{ev['title']}' ({ev['club_name']}). Approved Budget: INR {final_budget:,.0f}. Instructions: {instructions or 'Proceed smoothly.'}",
                  '/president/events' if a['role'] in ('Club President', 'President') else ('/secretary/events' if 'Secretary' in a['role'] else '/coordinator/events')))
        flash(f"Event '{ev['title']}' approved (Budget: INR {final_budget:,.0f}) and dispatched to President!", "success")
    else:
        conn.execute("""
            UPDATE events SET faculty_status = 'Rejected', status = 'Rejected', faculty_remarks = ?, faculty_instructions = ?
            WHERE id = ?
        """, (remarks, instructions, event_id))
        for a in conn.execute("SELECT id FROM admins WHERE assigned_club_id = ? AND status = 'Active'", (ev['club_id'],)).fetchall():
            conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type) VALUES (?, ?, 'Event Proposal Declined', ?, 'warning')",
                         (a['id'], ev['club_id'], f"Faculty Admin rejected '{ev['title']}'. Remarks: {remarks}"))
        flash(f"Event '{ev['title']}' rejected.", "info")

    log_faculty_audit(conn, admin, f'Event {decision}', f"{decision} '{ev['title']}' ({ev['club_name']})", related_club_id=ev['club_id'])
    conn.commit()
    conn.close()
    return redirect(url_for('admin_events'))


@app.route('/admin/events/<int:event_id>/status', methods=['POST'])
@admin_required
def admin_event_status(event_id):
    return admin_event_review(event_id)


@app.route('/admin/events/export-csv')
@admin_required
def admin_export_events_csv():
    conn = get_db_connection()
    rows = conn.execute("SELECT e.title, c.name as club_name, e.date, e.venue, e.total_estimated_cost, e.approved_budget, e.faculty_status FROM events e JOIN clubs c ON e.club_id = c.id ORDER BY e.date DESC").fetchall()
    conn.close()
    import io, csv
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Title", "Club", "Date", "Venue", "Estimated Cost", "Approved Budget", "Status"])
    for r in rows:
        w.writerow(list(r))
    return out.getvalue(), 200, {'Content-Type': 'text/csv', 'Content-Disposition': 'attachment; filename=events_budgets.csv'}


@app.route('/admin/reports')
@admin_required
def admin_reports():
    """Faculty Admin Central Reports & Complaints Resolution Center."""
    admin, unread_notif_count = get_current_faculty_admin()
    status_filter = request.args.get('status', 'All')
    conn = get_db_connection()
    q = """
        SELECT r.*, a.full_name as reporter_name, c.name as club_name
        FROM reports_issues r
        JOIN admins a ON r.reported_by_admin_id = a.id
        LEFT JOIN clubs c ON r.club_id = c.id
        WHERE 1=1
    """
    params = []
    if status_filter != 'All':
        q += " AND r.status = ?"
        params.append(status_filter)
    q += " ORDER BY CASE WHEN r.status = 'Pending' THEN 0 WHEN r.status = 'In Progress' THEN 1 ELSE 2 END, r.created_at DESC"
    reports = conn.execute(q, params).fetchall()
    conn.close()
    return render_template('faculty_reports.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='reports',
                           reports=reports, status_filter=status_filter)


@app.route('/admin/reports/<int:rep_id>/update', methods=['POST'])
@admin_required
def admin_report_update(rep_id):
    admin, _ = get_current_faculty_admin()
    new_status = request.form.get('status', 'In Progress').strip()
    admin_reply = request.form.get('admin_reply', '').strip()
    admin_instructions = request.form.get('admin_instructions', '').strip()
    conn = get_db_connection()
    rep = conn.execute("SELECT * FROM reports_issues WHERE id = ?", (rep_id,)).fetchone()
    if rep:
        hist_entry = f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] {new_status} by {admin['full_name']}: {admin_reply}"
        old_hist = rep['resolution_history'] or ''
        new_hist = (old_hist + "\n" + hist_entry).strip()
        conn.execute("""
            UPDATE reports_issues
            SET status = ?, admin_reply = COALESCE(NULLIF(?, ''), admin_reply),
                admin_instructions = COALESCE(NULLIF(?, ''), admin_instructions),
                resolution_history = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (new_status, admin_reply, admin_instructions, new_hist, rep_id))
        conn.execute("""
            INSERT INTO notifications (admin_id, club_id, title, message, type, link)
            VALUES (?, ?, ?, ?, 'info', '/reports')
        """, (rep['reported_by_admin_id'], rep['club_id'],
              f"Report {rep['report_code']} Updated: {new_status}",
              f"Faculty Admin updated your report '{rep['subject']}' to {new_status}. {admin_reply}"))
        log_faculty_audit(conn, admin, 'Report Updated', f"Report #{rep_id} set to {new_status}", related_club_id=rep['club_id'])
        conn.commit()
        flash(f"Report updated to {new_status} and reporter notified.", "success")
    conn.close()
    return redirect(url_for('admin_reports'))


@app.route('/admin/instructions', methods=['GET', 'POST'])
@admin_required
def admin_instructions():
    """Faculty Admin Instructions Dispatch to Presidents, Secretaries, Coordinators, or All Club Members."""
    admin, unread_notif_count = get_current_faculty_admin()
    conn = get_db_connection()
    if request.method == 'POST':
        target_club_id = request.form.get('target_club_id', type=int)
        target_role = request.form.get('target_role', 'All Club Members').strip()
        title = request.form.get('title', '').strip()
        inst_text = request.form.get('instruction_text', '').strip()
        if title and inst_text:
            conn.execute("""
                INSERT INTO faculty_instructions (sender_admin_id, target_club_id, target_role, title, instruction_text)
                VALUES (?, ?, ?, ?, ?)
            """, (admin['id'], target_club_id, target_role, title, inst_text))
            # Dispatch notifications to matching role(s)
            if target_role == 'All Club Members' and target_club_id:
                for a in conn.execute("SELECT id FROM admins WHERE assigned_club_id = ? AND status = 'Active'", (target_club_id,)).fetchall():
                    conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type) VALUES (?, ?, ?, ?, 'info')",
                                 (a['id'], target_club_id, f"Faculty Instruction: {title}", inst_text))
                for s in conn.execute("SELECT DISTINCT student_id FROM volunteer_applications WHERE club_id = ? AND status IN ('Accepted', 'Selected')", (target_club_id,)).fetchall():
                    conn.execute("INSERT INTO notifications (student_id, club_id, title, message, type) VALUES (?, ?, ?, ?, 'info')",
                                 (s['student_id'], target_club_id, f"Faculty Instruction: {title}", inst_text))
            else:
                q = "SELECT id, assigned_club_id FROM admins WHERE status = 'Active' AND role LIKE ?"
                p = [f"%{target_role.replace('Club ', '')}%"]
                if target_club_id:
                    q += " AND assigned_club_id = ?"
                    p.append(target_club_id)
                for a in conn.execute(q, p).fetchall():
                    conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type) VALUES (?, ?, ?, ?, 'info')",
                                 (a['id'], a['assigned_club_id'], f"Faculty Instruction: {title}", inst_text))
            conn.commit()
            flash(f"Faculty instruction '{title}' sent to {target_role}!", "success")
        conn.close()
        return redirect(url_for('admin_instructions'))

    clubs = conn.execute("SELECT id, name FROM clubs ORDER BY name ASC").fetchall()
    instructions_list = conn.execute("""
        SELECT fi.*, c.name as club_name, a.full_name as sender_name
        FROM faculty_instructions fi
        LEFT JOIN clubs c ON fi.target_club_id = c.id
        JOIN admins a ON fi.sender_admin_id = a.id
        ORDER BY fi.created_at DESC LIMIT 40
    """).fetchall()
    conn.close()
    return render_template('faculty_instructions.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='instructions',
                           clubs=clubs, instructions_list=instructions_list)


@app.route('/admin/presidents/application-decision/<int:app_id>', methods=['POST'])
@admin_required
def admin_president_application_decision(app_id):
    """Faculty Admin accepts or rejects Fourth Year President applications and assigns the President to the club."""
    admin, _ = get_current_faculty_admin()
    decision = request.form.get('decision', '').strip()
    remarks = request.form.get('remarks', '').strip()
    conn = get_db_connection()
    app_rec = conn.execute("SELECT va.*, c.name as club_name FROM volunteer_applications va JOIN clubs c ON va.club_id = c.id WHERE va.id = ?", (app_id,)).fetchone()
    if not app_rec or (app_rec['applied_position'] or 'Volunteer') != 'President':
        conn.close()
        flash("President application not found.", "danger")
        return redirect(url_for('admin_presidents'))

    student = conn.execute("SELECT * FROM students WHERE id = ?", (app_rec['student_id'],)).fetchone()
    if is_self_application(admin, student):
        conn.close()
        flash("Security Rule: You cannot approve or reject your own application.", "danger")
        return redirect(url_for('admin_presidents')), 403
    if decision == 'Accept':
        shortlist_note = remarks or 'Shortlisted for President interview by Faculty Admin'
        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Accepted', final_decision = 'Shortlisted', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?, assigned_approver_id = COALESCE(assigned_approver_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (shortlist_note, admin['full_name'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Accepted', shortlist_note, 'Faculty Admin', admin['id'])
        conn.execute("""
            INSERT INTO notifications (student_id, club_id, title, message, type, link)
            VALUES (?, ?, 'President Application Shortlisted!', ?, 'success', '/my-applications')
        """, (student['id'], app_rec['club_id'],
              f"Congratulations! Your President application ({app_rec['application_code'] or app_id}) for {app_rec['club_name']} has been shortlisted for the next stage. {shortlist_note}"))
        flash(f"Shortlisted {student['name']} for Club President of {app_rec['club_name']}! You can now schedule their interview.", "success")
    elif decision == 'Pending':
        pend_note = remarks or 'Marked Pending Review'
        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Pending', final_decision = 'Pending', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?, assigned_approver_id = COALESCE(assigned_approver_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (pend_note, admin['full_name'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Pending', pend_note, 'Faculty Admin', admin['id'])
        conn.execute("INSERT INTO notifications (student_id, club_id, title, message, type, link) VALUES (?, ?, 'President Application Status: Pending', ?, 'info', '/my-applications')",
                     (student['id'], app_rec['club_id'], f"Your President application for {app_rec['club_name']} is Pending review. {pend_note}"))
        flash("President application marked Pending.", "info")
    else:
        rej_note = remarks or 'Not selected'
        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Rejected', final_decision = 'Rejected', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?, assigned_approver_id = COALESCE(assigned_approver_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP, result_published_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (rej_note, admin['full_name'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Rejected', rej_note, 'Faculty Admin', admin['id'])
        conn.execute("INSERT INTO notifications (student_id, club_id, title, message, type, link) VALUES (?, ?, 'President Application Update', ?, 'warning', '/my-applications')",
                     (student['id'], app_rec['club_id'], f"Your President application for {app_rec['club_name']} has been rejected. Remarks: {rej_note}"))
        flash("President application rejected.", "info")

    log_faculty_audit(conn, admin, f"President Application {decision}", f"{student['name']} for {app_rec['club_name']}", related_club_id=app_rec['club_id'])
    conn.commit()
    conn.close()
    return redirect(url_for('admin_presidents'))


@app.route('/admin/announcements', methods=['GET', 'POST'])
@admin_required
def admin_announcements():
    admin, unread_notif_count = get_current_faculty_admin()
    conn = get_db_connection()

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        message = request.form.get('message', '').strip()
        category = request.form.get('category', 'General').strip()
        target_audience = request.form.get('target_audience', 'All Students').strip()
        target_club_id = request.form.get('target_club_id', 0, type=int)
        publish_date = request.form.get('publish_date', '').strip()
        expiry_date = request.form.get('expiry_date', '').strip()
        priority = request.form.get('priority', 'Normal').strip()
        status = request.form.get('status', 'Published').strip()

        if not title or not message:
            conn.close()
            flash("Title and message are required.", "danger")
            return redirect(url_for('admin_announcements'))

        club_val = target_club_id if target_club_id and target_club_id > 0 else None
        conn.execute("""
            INSERT INTO club_announcements (
                club_id, scope, target_club_id, title, message, category,
                publish_date, expiry_date, target_audience, priority, status, created_by_admin_id
            ) VALUES (?, 'Institutional', ?, ?, ?, ?, COALESCE(NULLIF(?, ''), date('now')), ?, ?, ?, ?, ?)
        """, (club_val, club_val, title, message, category,
              publish_date, expiry_date, target_audience, priority, status, admin['id']))

        if status == 'Published':
            conn.execute("INSERT INTO notices (title, content, posted_by, target_audience) VALUES (?, ?, ?, ?)",
                         (f"[College Admin] {title}", message, admin['full_name'], target_audience))

            # Dispatch notifications to relevant roles/students
            if target_audience in ['All Students', 'All Clubs']:
                for s in conn.execute("SELECT id FROM students").fetchall():
                    conn.execute("INSERT INTO notifications (student_id, title, message, type) VALUES (?, ?, ?, 'info')",
                                 (s['id'], f"College Announcement: {title}", message))
            if target_audience in ['All Clubs', 'All Presidents']:
                for p in conn.execute("SELECT id, student_id FROM admins WHERE role = 'Club President' AND status = 'Active'").fetchall():
                    conn.execute("INSERT INTO notifications (admin_id, student_id, title, message, type) VALUES (?, ?, ?, ?, 'info')",
                                 (p['id'], p['student_id'], f"Faculty Admin Broadcast: {title}", message))
            if target_audience in ['All Clubs', 'All Secretaries']:
                for sc in conn.execute("SELECT id, student_id FROM admins WHERE role = 'Club Secretary' AND status = 'Active'").fetchall():
                    conn.execute("INSERT INTO notifications (admin_id, student_id, title, message, type) VALUES (?, ?, ?, ?, 'info')",
                                 (sc['id'], sc['student_id'], f"Faculty Admin Broadcast: {title}", message))
            if target_audience in ['All Clubs', 'All Coordinators']:
                for co in conn.execute("SELECT id, student_id FROM admins WHERE role IN ('Club Coordinator', 'Coordinator') AND status = 'Active'").fetchall():
                    conn.execute("INSERT INTO notifications (admin_id, student_id, title, message, type) VALUES (?, ?, ?, ?, 'info')",
                                 (co['id'], co['student_id'], f"Faculty Admin Broadcast: {title}", message))
            if target_audience == 'Selected Club' and target_club_id:
                for a in conn.execute("SELECT id, student_id FROM admins WHERE assigned_club_id = ? AND status = 'Active'", (target_club_id,)).fetchall():
                    conn.execute("INSERT INTO notifications (admin_id, student_id, club_id, title, message, type) VALUES (?, ?, ?, ?, ?, 'info')",
                                 (a['id'], a['student_id'], target_club_id, f"Faculty Notice: {title}", message))

        log_faculty_audit(conn, admin, 'Announcement Published', f"Published '{title}' to {target_audience} ({status})")
        conn.commit()
        conn.close()
        flash(f"College-wide announcement '{title}' saved and dispatched!", "success")
        return redirect(url_for('admin_announcements'))

    announcements = conn.execute("""
        SELECT ca.*, c.name as club_name
        FROM club_announcements ca LEFT JOIN clubs c ON ca.target_club_id = c.id
        ORDER BY ca.created_at DESC
    """).fetchall()
    clubs = conn.execute("SELECT id, name FROM clubs ORDER BY name").fetchall()
    conn.close()
    return render_template('faculty_announcements.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='announcements',
                           announcements=announcements, clubs=clubs)


@app.route('/admin/announcements/<int:ann_id>/action', methods=['POST'])
@admin_required
def admin_announcement_action(ann_id):
    admin, _ = get_current_faculty_admin()
    action = request.form.get('action')
    conn = get_db_connection()
    if action in ['Published', 'Archived']:
        conn.execute("UPDATE club_announcements SET status = ? WHERE id = ?", (action, ann_id))
        log_faculty_audit(conn, admin, 'Announcement Status Updated', f"Announcement #{ann_id} marked {action}")
        conn.commit()
        flash(f"Announcement marked as {action}.", "info")
    conn.close()
    return redirect(url_for('admin_announcements'))


# --- 16. NOTIFICATION CENTER ---
@app.route('/admin/notifications')
@admin_required
def admin_notifications():
    admin, unread_notif_count = get_current_faculty_admin()
    filter_mode = request.args.get('filter', 'all')
    conn = get_db_connection()
    query = """
        SELECT n.*, c.name as club_name
        FROM notifications n LEFT JOIN clubs c ON n.club_id = c.id
        WHERE n.admin_id = ?
    """
    params = [admin['id']]
    if filter_mode == 'unread':
        query += " AND n.is_read = 0"
    query += " ORDER BY n.created_at DESC"
    notifications_list = conn.execute(query, params).fetchall()
    conn.close()
    return render_template('faculty_notifications.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='notifications',
                           notifications_list=notifications_list, filter_mode=filter_mode)


@app.route('/admin/notifications/<int:notif_id>/read', methods=['POST'])
@admin_required
def admin_mark_notif_read(notif_id):
    admin, _ = get_current_faculty_admin()
    conn = get_db_connection()
    conn.execute("UPDATE notifications SET is_read = 1 WHERE id = ? AND admin_id = ?", (notif_id, admin['id']))
    conn.commit()
    conn.close()
    return redirect(url_for('admin_notifications'))


@app.route('/admin/notifications/read-all', methods=['POST'])
@admin_required
def admin_mark_all_notifs_read():
    admin, _ = get_current_faculty_admin()
    conn = get_db_connection()
    conn.execute("UPDATE notifications SET is_read = 1 WHERE admin_id = ?", (admin['id'],))
    conn.commit()
    conn.close()
    flash("All notifications marked as read.", "info")
    return redirect(url_for('admin_notifications'))


# --- 17. INSTITUTIONAL ANALYTICS & REPORTS ---
@app.route('/admin/analytics')
@admin_required
def admin_analytics():
    admin, unread_notif_count = get_current_faculty_admin()
    conn = get_db_connection()

    total_clubs = conn.execute("SELECT COUNT(*) as cnt FROM clubs WHERE verification_status IN ('Verified Active', 'Active')").fetchone()['cnt']
    total_students = conn.execute("SELECT COUNT(*) as cnt FROM students").fetchone()['cnt']
    participating_students = conn.execute("SELECT COUNT(DISTINCT student_id) as cnt FROM club_registrations WHERE status IN ('Selected', 'Approved', 'Active')").fetchone()['cnt']
    total_apps = conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications").fetchone()['cnt']
    total_selected = conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE status = 'Selected'").fetchone()['cnt']
    total_events = conn.execute("SELECT COUNT(*) as cnt FROM events").fetchone()['cnt']
    total_event_regs = conn.execute("SELECT COUNT(*) as cnt FROM event_registrations").fetchone()['cnt']

    # Chart 1: Club Category Distribution (Pie)
    cat_rows = conn.execute("SELECT category, COUNT(*) as cnt FROM clubs GROUP BY category ORDER BY cnt DESC LIMIT 6").fetchall()
    cat_labels = [r['category'][:24] for r in cat_rows] or ['Technical']
    cat_values = [r['cnt'] for r in cat_rows] or [1]

    # Chart 2: Monthly Membership Growth (Line)
    mem_rows = conn.execute("SELECT strftime('%Y-%m', registered_at) as m, COUNT(*) as cnt FROM club_registrations GROUP BY m ORDER BY m ASC LIMIT 6").fetchall()
    mem_labels = [r['m'] or '2026-11' for r in mem_rows] or ['2026-11']
    mem_values = [r['cnt'] for r in mem_rows] or [0]

    # Chart 3: Recruitment Statistics (Bar)
    rec_rows = conn.execute("SELECT status, COUNT(*) as cnt FROM volunteer_applications GROUP BY status").fetchall()
    rec_labels = [r['status'] for r in rec_rows] or ['Applied']
    rec_values = [r['cnt'] for r in rec_rows] or [0]

    # Chart 4: Department-wise Participation (Bar)
    dept_rows = conn.execute("SELECT department, COUNT(*) as cnt FROM students GROUP BY department ORDER BY cnt DESC LIMIT 6").fetchall()
    dept_labels = [r['department'][:20] for r in dept_rows] or ['Computer']
    dept_values = [r['cnt'] for r in dept_rows] or [0]

    # Chart 5: Event Participation Trends (Line)
    ev_rows = conn.execute("SELECT e.title, COUNT(er.id) as cnt FROM events e LEFT JOIN event_registrations er ON er.event_id = e.id GROUP BY e.id ORDER BY e.date ASC LIMIT 6").fetchall()
    ev_labels = [r['title'][:18] for r in ev_rows] or ['Events']
    ev_values = [r['cnt'] for r in ev_rows] or [0]

    # Chart 6: Club Activity Comparison (Bar)
    act_rows = conn.execute("""
        SELECT c.name,
               (SELECT COUNT(*) FROM club_registrations cr WHERE cr.club_id = c.id) +
               (SELECT COUNT(*) FROM events e WHERE e.club_id = c.id) as score
        FROM clubs c ORDER BY score DESC LIMIT 6
    """).fetchall()
    act_labels = [r['name'][:18] for r in act_rows] or ['Coding Club']
    act_values = [r['score'] for r in act_rows] or [0]

    conn.close()
    return render_template('faculty_analytics.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='analytics',
                           total_clubs=total_clubs, total_students=total_students,
                           participating_students=participating_students, total_apps=total_apps,
                           total_selected=total_selected, total_events=total_events, total_event_regs=total_event_regs,
                           cat_labels=cat_labels, cat_values=cat_values,
                           mem_labels=mem_labels, mem_values=mem_values,
                           rec_labels=rec_labels, rec_values=rec_values,
                           dept_labels=dept_labels, dept_values=dept_values,
                           ev_labels=ev_labels, ev_values=ev_values,
                           act_labels=act_labels, act_values=act_values)


@app.route('/admin/analytics/export-csv')
@admin_required
def admin_export_analytics_csv():
    conn = get_db_connection()
    rows = conn.execute("""
        SELECT c.name, c.category, c.faculty_coordinator,
               (SELECT COUNT(*) FROM club_registrations cr WHERE cr.club_id = c.id AND cr.status IN ('Selected', 'Approved', 'Active')) as members,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.club_id = c.id) as applications,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.club_id = c.id AND va.status = 'Selected') as selected_vols,
               (SELECT COUNT(*) FROM events e WHERE e.club_id = c.id) as events
        FROM clubs c ORDER BY members DESC
    """).fetchall()
    conn.close()
    import csv, io
    from flask import Response
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(['Club Name', 'Category', 'Faculty In-charge', 'Active Members', 'Volunteer Applications', 'Selected Volunteers', 'Total Events'])
    for r in rows:
        w.writerow([r['name'], r['category'], r['faculty_coordinator'], r['members'], r['applications'], r['selected_vols'], r['events']])
    return Response(out.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment;filename=institutional_analytics_report.csv'})


# --- 18. AUDIT LOGS & ADMINISTRATIVE HISTORY ---
@app.route('/admin/audit-logs')
@admin_required
def admin_audit_logs():
    admin, unread_notif_count = get_current_faculty_admin()
    role_filter = request.args.get('role', 'all')
    action_filter = request.args.get('action', '').strip()
    search_q = request.args.get('q', '').strip()
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 20

    conn = get_db_connection()
    query = """
        SELECT al.*, c.name as club_name
        FROM audit_logs al LEFT JOIN clubs c ON al.related_club_id = c.id
        WHERE 1=1
    """
    params = []
    if role_filter != 'all':
        query += " AND al.actor_role = ?"
        params.append(role_filter)
    if action_filter:
        query += " AND al.action LIKE ?"
        params.append(f"%{action_filter}%")
    if search_q:
        query += " AND (al.actor_name LIKE ? OR al.details LIKE ? OR al.action LIKE ?)"
        w = f"%{search_q}%"
        params.extend([w, w, w])
    query += " ORDER BY al.timestamp DESC"

    all_logs = conn.execute(query, params).fetchall()
    total_count = len(all_logs)
    total_pages = max(1, (total_count + per_page - 1) // per_page)
    logs_page = all_logs[(page - 1) * per_page : page * per_page]
    roles = [r['actor_role'] for r in conn.execute("SELECT DISTINCT actor_role FROM audit_logs WHERE actor_role IS NOT NULL").fetchall()]
    conn.close()

    return render_template('faculty_audit_logs.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='audit_logs',
                           logs=logs_page, roles=roles, total_count=total_count, page=page, total_pages=total_pages,
                           role_filter=role_filter, action_filter=action_filter, search_q=search_q)


# --- 19. SYSTEM SETTINGS ---
@app.route('/admin/settings', methods=['GET', 'POST'])
@admin_required
def admin_settings():
    admin, unread_notif_count = get_current_faculty_admin()
    conn = get_db_connection()
    if request.method == 'POST':
        for key in request.form:
            if key == 'csrf_token':
                continue
            val = request.form.get(key, '').strip()
            conn.execute("UPDATE system_settings SET setting_value = ?, updated_at = CURRENT_TIMESTAMP, updated_by = ? WHERE setting_key = ?",
                         (val, admin['id'], key))
        log_faculty_audit(conn, admin, 'System Settings Updated', 'Updated institutional configuration parameters')
        conn.commit()
        flash("System settings saved successfully!", "success")
        conn.close()
        return redirect(url_for('admin_settings'))

    settings = conn.execute("SELECT * FROM system_settings ORDER BY category, setting_key").fetchall()
    conn.close()
    return render_template('faculty_settings.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='settings',
                           settings=settings)


# --- 20. FACULTY ADMIN PROFILE ---
@app.route('/admin/profile', methods=['GET', 'POST'])
@admin_required
def admin_profile():
    admin, unread_notif_count = get_current_faculty_admin()
    conn = get_db_connection()
    if request.method == 'POST':
        full_name = request.form.get('full_name', '').strip()
        email = request.form.get('email', '').strip()
        designation = request.form.get('designation', '').strip()
        department = request.form.get('department', '').strip()
        phone = request.form.get('phone', '').strip()
        faculty_id = request.form.get('faculty_id', '').strip()

        if full_name and email:
            conn.execute("""
                UPDATE admins SET full_name = ?, email = ?, designation = ?, department = ?, phone = ?, faculty_id = ?
                WHERE id = ?
            """, (full_name, email, designation, department, phone, faculty_id, admin['id']))
            session['admin_name'] = full_name
            log_faculty_audit(conn, admin, 'Admin Profile Updated', f"Updated Faculty Admin profile for {full_name}")
            conn.commit()
            flash("Profile updated successfully!", "success")
            admin = conn.execute("SELECT * FROM admins WHERE id = ?", (admin['id'],)).fetchone()

    conn.close()
    return render_template('faculty_profile.html',
                           admin=admin, unread_notif_count=unread_notif_count, active_page='profile')


@app.route('/admin/profile/change-password', methods=['POST'])
@admin_required
def admin_change_password():
    admin, _ = get_current_faculty_admin()
    cur_pwd = request.form.get('current_password', '')
    new_pwd = request.form.get('new_password', '')
    confirm_pwd = request.form.get('confirm_password', '')

    if not check_password_hash(admin['password'], cur_pwd):
        flash("Current password is incorrect.", "danger")
        return redirect(url_for('admin_profile'))
    if len(new_pwd) < 6 or new_pwd != confirm_pwd:
        flash("New passwords must match and be at least 6 characters.", "warning")
        return redirect(url_for('admin_profile'))

    conn = get_db_connection()
    conn.execute("UPDATE admins SET password = ? WHERE id = ?", (generate_password_hash(new_pwd), admin['id']))
    log_faculty_audit(conn, admin, 'Password Changed', 'Faculty Admin changed account password securely')
    conn.commit()
    conn.close()
    flash("Password updated successfully!", "success")
    return redirect(url_for('admin_profile'))


# -------------------------------------------------------------
# 3. HIERARCHY LEVEL B: SIMPLIFIED CLUB PRESIDENT PORTAL
# -------------------------------------------------------------

def get_current_president():
    """Verify active Club President and return (admin, assigned_clubs, active_club, unread_notif_count)."""
    if 'admin_id' not in session or session.get('admin_role') not in ['Club President', 'President']:
        return None, [], None, 0
    conn = get_db_connection()
    admin = conn.execute("SELECT * FROM admins WHERE id = ? AND status = 'Active'", (session['admin_id'],)).fetchone()
    if not admin or admin['role'] not in ['Club President', 'President']:
        conn.close()
        return None, [], None, 0
    assigned_clubs = get_authority_clubs(conn, admin)
    if not assigned_clubs:
        conn.close()
        return None, [], None, 0
    active_club = assigned_clubs[0]
    unread_n = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    unread_m = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    conn.close()
    return admin, assigned_clubs, active_club, unread_n + unread_m


@app.route('/president/dashboard')
def president_dashboard():
    """President Dashboard: Merged Multi-Club Leadership, Teams, Secretary Apps, Requirements & Events with Club Filter."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_president()
    if not admin or not active_club:
        flash("Access Denied: Requires active Club President credentials.", "danger")
        return redirect(url_for('unified_login'))

    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()

    leaders = resolve_club_leadership(conn, filtered_club or active_club)
    secretaries = conn.execute(f"""
        SELECT a.*, GROUP_CONCAT(c.name, ' & ') as club_name
        FROM admins a
        JOIN clubs c ON (c.id = a.assigned_club_id OR c.id IN (SELECT aca2.club_id FROM authority_club_assignments aca2 WHERE aca2.admin_id = a.id AND aca2.role = 'Secretary') OR c.id IN (SELECT sca2.club_id FROM secretary_club_assignments sca2 WHERE sca2.secretary_id = a.id))
        WHERE c.id IN ({ph}) AND a.role IN ('Club Secretary', 'Secretary') AND a.status = 'Active'
        GROUP BY a.id
        ORDER BY a.full_name ASC
    """, scoped_ids).fetchall() if scoped_ids else []
    secretary = secretaries[0] if secretaries else leaders['secretary']
    secretary_name = ", ".join(s['full_name'] for s in secretaries) if secretaries else leaders['secretary_name']

    coordinators = conn.execute(f"""
        SELECT a.*, GROUP_CONCAT(c.name, ' & ') as club_name
        FROM admins a
        JOIN clubs c ON (c.id = a.assigned_club_id OR c.id IN (SELECT aca2.club_id FROM authority_club_assignments aca2 WHERE aca2.admin_id = a.id AND aca2.role = 'Coordinator'))
        WHERE c.id IN ({ph}) AND a.role IN ('Club Coordinator', 'Coordinator') AND a.status = 'Active'
        GROUP BY a.id
        ORDER BY a.full_name ASC
    """, scoped_ids).fetchall() if scoped_ids else []
    coordinator_names = ", ".join(co['full_name'] for co in coordinators) if coordinators else leaders['coordinator_names']

    volunteers = conn.execute(f"""
        SELECT va.*, s.name as student_name, s.roll_no, s.department, s.year, c.name as club_name
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        WHERE va.club_id IN ({ph}) AND COALESCE(va.applied_position, 'Volunteer') = 'Volunteer' AND va.status IN ('Accepted', 'Selected')
        ORDER BY va.result_published_at DESC LIMIT 8
    """, scoped_ids).fetchall() if scoped_ids else []
    volunteers_count = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE club_id IN ({ph}) AND COALESCE(applied_position, 'Volunteer') = 'Volunteer' AND status IN ('Accepted', 'Selected')", scoped_ids).fetchone()['cnt'] if scoped_ids else 0
    pending_sec_apps = conn.execute(f"""
        SELECT COUNT(*) as cnt FROM volunteer_applications
        WHERE club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(applied_position), ''), 'Volunteer') = 'Secretary'
          AND COALESCE(NULLIF(TRIM(approving_authority_role), ''), 'President') = 'President'
          AND status IN ('Submitted', 'Pending', 'Under Review')
          AND (assigned_approver_id = ? OR assigned_approver_id IS NULL)
    """, scoped_ids + [admin['id']]).fetchone()['cnt'] if scoped_ids else 0
    accepted_sec_apps = conn.execute(f"""
        SELECT COUNT(*) as cnt FROM volunteer_applications
        WHERE club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(applied_position), ''), 'Volunteer') = 'Secretary'
          AND status IN ('Accepted', 'Shortlisted', 'Interview Scheduled', 'Selected')
    """, scoped_ids).fetchone()['cnt'] if scoped_ids else 0
    rejected_sec_apps = conn.execute(f"""
        SELECT COUNT(*) as cnt FROM volunteer_applications
        WHERE club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(applied_position), ''), 'Volunteer') = 'Secretary'
          AND status = 'Rejected'
    """, scoped_ids).fetchone()['cnt'] if scoped_ids else 0
    recent_sec_apps = conn.execute(f"""
        SELECT va.*, s.name as student_name, s.roll_no as student_code, c.name as club_name,
               COALESCE(vp.title, va.preferred_position, 'Secretary') as req_title
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') = 'Secretary'
          AND (va.assigned_approver_id = ? OR va.assigned_approver_id IS NULL)
        ORDER BY CASE WHEN va.status IN ('Pending', 'Submitted', 'Under Review') THEN 0 ELSE 1 END, va.applied_at DESC
        LIMIT 8
    """, scoped_ids + [admin['id']]).fetchall() if scoped_ids else []
    pending_total_apps = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE club_id IN ({ph}) AND status IN ('Submitted', 'Pending', 'Under Review')", scoped_ids).fetchone()['cnt'] if scoped_ids else 0
    pending_req_forwards = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_positions WHERE club_id IN ({ph}) AND approval_status = 'Pending Approval' AND COALESCE(forwarded_to_role, '') = 'Club President'", scoped_ids).fetchone()['cnt'] if scoped_ids else 0
    pending_reqs_list = conn.execute(f"""
        SELECT vp.*, c.name as club_name, COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Secretary') as creator_name
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id)
        WHERE vp.club_id IN ({ph}) AND vp.approval_status = 'Pending Approval'
        ORDER BY vp.created_at DESC LIMIT 6
    """, scoped_ids).fetchall() if scoped_ids else []
    club_requests = conn.execute("SELECT * FROM club_registration_requests WHERE president_admin_id = ? OR applicant_email = ? ORDER BY created_at DESC LIMIT 5", (admin['id'], admin['email'] or '')).fetchall()
    events_list = conn.execute(f"SELECT e.*, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id WHERE e.club_id IN ({ph}) ORDER BY e.created_at DESC LIMIT 6", scoped_ids).fetchall() if scoped_ids else []
    recent_reports = conn.execute(f"""
        SELECT r.*, c.name as club_name, a.full_name as reporter_name
        FROM reports_issues r
        JOIN clubs c ON r.club_id = c.id
        JOIN admins a ON r.reported_by_admin_id = a.id
        WHERE r.club_id IN ({ph})
        ORDER BY r.created_at DESC LIMIT 5
    """, scoped_ids).fetchall() if scoped_ids else []
    faculty_instructions = conn.execute(f"""
        SELECT fi.*, a.full_name as sender_name, c.name as club_name
        FROM faculty_instructions fi
        JOIN admins a ON fi.sender_admin_id = a.id
        LEFT JOIN clubs c ON fi.target_club_id = c.id
        WHERE fi.target_role IN ('Club President', 'All Club Members') AND (fi.target_club_id IS NULL OR fi.target_club_id IN ({ph}))
        ORDER BY fi.created_at DESC LIMIT 6
    """, scoped_ids).fetchall() if scoped_ids else []
    conn.close()

    return render_template('president_dashboard.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='dashboard',
                           secretary=secretary, secretaries=secretaries, secretary_name=secretary_name,
                           coordinator_names=coordinator_names, coordinators=coordinators,
                           volunteers=volunteers, volunteers_count=volunteers_count,
                           pending_sec_apps=pending_sec_apps, accepted_sec_apps=accepted_sec_apps,
                           rejected_sec_apps=rejected_sec_apps, recent_sec_apps=recent_sec_apps,
                           pending_total_apps=pending_total_apps, pending_req_forwards=pending_req_forwards,
                           pending_reqs_list=pending_reqs_list, recent_reports=recent_reports,
                           club_requests=club_requests, events_list=events_list, faculty_instructions=faculty_instructions)


@app.route('/president/create-club', methods=['GET', 'POST'])
def president_create_club():
    """President submits a New Club Creation Request to Faculty Admin (NOT published until Faculty Admin approves)."""
    admin, assigned_clubs, club, unread_notif_count = get_current_president()
    if not admin:
        return redirect(url_for('unified_login'))

    conn = get_db_connection()
    if request.method == 'POST':
        proposed_name = request.form.get('proposed_club_name', '').strip()
        category = request.form.get('category', 'Technical').strip()
        description = request.form.get('description', '').strip()
        objectives = request.form.get('objectives', '').strip()
        activities = request.form.get('activities', '').strip()
        faculty_coord = request.form.get('proposed_faculty_incharge', '').strip()
        faculty_email = request.form.get('faculty_email', '').strip()
        contact_details = request.form.get('contact_details', '').strip()
        logo_path = save_uploaded_file(request.files.get('club_logo'), 'club_logos', f'req_club_{admin["id"]}')

        if not (proposed_name and description and faculty_coord):
            flash("Club Name, Description, and Faculty Coordinator are required.", "danger")
        else:
            conn.execute("""
                INSERT INTO club_registration_requests (
                    proposed_club_name, category, description, objectives, activities, logo_path,
                    proposed_faculty_incharge, faculty_email, contact_details, proposed_president_name,
                    applicant_email, department, status, president_admin_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?)
            """, (proposed_name, category, description, objectives, activities, logo_path,
                  faculty_coord, faculty_email, contact_details, admin['full_name'],
                  admin['email'], admin['department'] or 'VIT', admin['id']))
            for fa in conn.execute("SELECT id FROM admins WHERE role = 'Faculty Admin' AND status = 'Active'").fetchall():
                conn.execute("""
                    INSERT INTO notifications (admin_id, title, message, type, link)
                    VALUES (?, 'New Club Creation Request', ?, 'info', '/admin/club-requests')
                """, (fa['id'], f"President {admin['full_name']} submitted request for new club '{proposed_name}'."))
            conn.commit()
            flash(f"Club creation request for '{proposed_name}' sent to Faculty Admin for approval!", "success")
            conn.close()
            return redirect(url_for('president_create_club'))

    requests_list = conn.execute("""
        SELECT * FROM club_registration_requests
        WHERE president_admin_id = ? OR LOWER(applicant_email) = LOWER(?)
        ORDER BY created_at DESC
    """, (admin['id'], admin['email'] or '')).fetchall()
    conn.close()
    return render_template('president_create_club.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=club,
                           club_scope_label=format_club_scope_label(assigned_clubs),
                           unread_notif_count=unread_notif_count,
                           active_page='create_club', requests_list=requests_list)


@app.route('/president/club-overview')
def president_club_overview():
    """President Club Management: All club members (Secretaries, Coordinators, Volunteers), pending apps, requirements & messaging links."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_president()
    if not admin:
        return redirect(url_for('unified_login'))
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()
    leaders = resolve_club_leadership(conn, filtered_club or active_club)
    secretaries = conn.execute(f"""
        SELECT a.*, GROUP_CONCAT(c.name, ' & ') as club_name
        FROM admins a
        JOIN clubs c ON (c.id = a.assigned_club_id OR c.id IN (SELECT aca2.club_id FROM authority_club_assignments aca2 WHERE aca2.admin_id = a.id AND aca2.role = 'Secretary') OR c.id IN (SELECT sca2.club_id FROM secretary_club_assignments sca2 WHERE sca2.secretary_id = a.id))
        WHERE c.id IN ({ph}) AND a.role IN ('Club Secretary', 'Secretary') AND a.status = 'Active'
        GROUP BY a.id
        ORDER BY a.full_name ASC
    """, scoped_ids).fetchall() if scoped_ids else []
    secretary = secretaries[0] if secretaries else leaders['secretary']
    coordinators = conn.execute(f"""
        SELECT a.*, GROUP_CONCAT(c.name, ' & ') as club_name
        FROM admins a
        JOIN clubs c ON (c.id = a.assigned_club_id OR c.id IN (SELECT aca2.club_id FROM authority_club_assignments aca2 WHERE aca2.admin_id = a.id AND aca2.role = 'Coordinator'))
        WHERE c.id IN ({ph}) AND a.role IN ('Club Coordinator', 'Coordinator') AND a.status = 'Active'
        GROUP BY a.id
        ORDER BY a.full_name ASC
    """, scoped_ids).fetchall() if scoped_ids else []
    volunteers = conn.execute(f"""
        SELECT va.*, s.id as sid, s.name as student_name, s.roll_no, s.email as student_email, s.department, s.year, s.profile_picture,
               c.name as club_name
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        WHERE va.club_id IN ({ph}) AND COALESCE(va.applied_position, 'Volunteer') = 'Volunteer' AND va.status IN ('Accepted', 'Selected')
        ORDER BY va.result_published_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    pending_apps = conn.execute(f"""
        SELECT va.*, s.name as student_name, s.roll_no, s.year as student_year, c.name as club_name,
               COALESCE(vp.title, va.preferred_position, va.applied_position) as req_title
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.club_id IN ({ph}) AND va.status IN ('Pending', 'Submitted', 'Under Review')
        ORDER BY va.applied_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    requirements = conn.execute(f"""
        SELECT vp.*, c.name as club_name, COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Club Leadership') as creator_name
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE vp.club_id IN ({ph}) ORDER BY vp.created_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    events_list = conn.execute(f"SELECT e.*, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id WHERE e.club_id IN ({ph}) ORDER BY e.date DESC", scoped_ids).fetchall() if scoped_ids else []
    reports = conn.execute(f"SELECT r.*, c.name as club_name, a.full_name as reporter_name FROM reports_issues r JOIN clubs c ON r.club_id = c.id JOIN admins a ON r.reported_by_admin_id = a.id WHERE r.club_id IN ({ph}) ORDER BY r.created_at DESC", scoped_ids).fetchall() if scoped_ids else []
    instructions = conn.execute(f"SELECT pi.*, c.name as club_name FROM president_instructions pi JOIN clubs c ON pi.club_id = c.id WHERE pi.club_id IN ({ph}) ORDER BY pi.created_at DESC", scoped_ids).fetchall() if scoped_ids else []
    conn.close()
    return render_template('president_club_overview.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='club_overview',
                           secretary=secretary, secretaries=secretaries, coordinators=coordinators,
                           volunteers=volunteers, pending_apps=pending_apps,
                           requirements=requirements, events_list=events_list, reports=reports, instructions=instructions)


@app.route('/president/positions', methods=['GET', 'POST'])
def president_positions():
    """President publishes Secretary/Club positions, reviews Secretary requirements & forwards President requirements to Faculty Admin."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_president()
    if not admin:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()
    if request.method == 'POST':
        target_club_id = request.form.get('club_id', type=int) or (filtered_club['id'] if filtered_club else active_club['id'])
        if target_club_id not in assigned_club_ids:
            conn.close()
            flash("Unauthorized club selection.", "danger")
            return redirect(url_for('president_positions')), 403
        target_club = conn.execute("SELECT * FROM clubs WHERE id = ?", (target_club_id,)).fetchone()
        position_type = request.form.get('position_type', 'Secretary').strip()
        if position_type not in ('Secretary', 'Coordinator', 'Volunteer', 'President'):
            position_type = 'Secretary'
        forward_to_faculty = (request.form.get('forward_to_faculty') == '1') or (position_type == 'President')
        eligibility = YEAR_BY_POSITION.get(position_type, 'Open')
        title = request.form.get('title', position_type).strip()
        members_required = max(1, request.form.get('members_required', type=int) or 1)
        responsibilities = request.form.get('responsibilities', '').strip()
        skills_required = request.form.get('skills_required', '').strip()
        deadline = request.form.get('deadline', '').strip()

        if forward_to_faculty:
            conn.execute("""
                INSERT INTO volunteer_positions (
                    club_id, published_by_admin_id, published_by_role, created_by_name, position_type, eligibility,
                    recruitment_title, title, responsibilities, skills_required, members_required, vacancies,
                    required_campus, opening_date, deadline, status, approval_status, forwarded_to_role
                ) VALUES (?, ?, 'Club President', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, date('now'), ?, 'Draft', 'Pending Approval', 'Faculty Admin')
            """, (target_club_id, admin['id'], admin['full_name'], position_type, eligibility, f"{title} ({position_type})", title,
                  responsibilities, skills_required, members_required, members_required,
                  target_club['campus'] or 'VIT Bibwewadi', deadline))
            for fa in conn.execute("SELECT id FROM admins WHERE role = 'Faculty Admin' AND status = 'Active'").fetchall():
                conn.execute("""
                    INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                    VALUES (?, ?, 'Requirement Forwarded for Faculty Approval', ?, 'info', '/admin/requirements')
                """, (fa['id'], target_club_id, f"President {admin['full_name']} forwarded {position_type} requirement '{title}' ({members_required}) for {target_club['name']}."))
            conn.commit()
            flash(f"Requirement '{title}' for {target_club['name']} forwarded to Faculty Admin for approval!", "success")
            conn.close()
            return redirect(url_for('president_positions', club_id=club_filter))

        conn.execute("""
            INSERT INTO volunteer_positions (
                club_id, published_by_admin_id, published_by_role, created_by_name, position_type, eligibility,
                recruitment_title, title, responsibilities, skills_required, members_required, vacancies,
                required_campus, opening_date, deadline, status, approval_status
            ) VALUES (?, ?, 'Club President', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, date('now'), ?, 'Open', 'Approved')
        """, (target_club_id, admin['id'], admin['full_name'], position_type, eligibility, f"{title} ({position_type})", title,
              responsibilities, skills_required, members_required, members_required,
              target_club['campus'] or 'VIT Bibwewadi', deadline))

        for st in conn.execute("SELECT id FROM students").fetchall():
            conn.execute("""
                INSERT INTO notifications (student_id, club_id, title, message, type, link)
                VALUES (?, ?, ?, ?, 'info', '/student/requirements')
            """, (st['id'], target_club_id, f"New {position_type} Requirement: {target_club['name']}",
                  f"{target_club['name']} requires {members_required} {position_type}(s) for '{title}'. Deadline: {deadline or 'Open'}."))

        for fa in conn.execute("SELECT id FROM admins WHERE role = 'Faculty Admin' AND status = 'Active'").fetchall():
            conn.execute("""
                INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                VALUES (?, ?, 'President Published Recruitment Requirement', ?, 'info', '/admin/requirements')
            """, (fa['id'], target_club_id, f"President {admin['full_name']} published {position_type} requirement ({members_required}) for {target_club['name']}."))

        conn.commit()
        flash(f"Published {position_type} requirement ({members_required} positions) for {target_club['name']}!", "success")
        conn.close()
        return redirect(url_for('president_positions', club_id=club_filter))

    requirements = conn.execute(f"""
        SELECT vp.*, c.name as club_name,
               COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Club Leadership') as creator_name,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id) as app_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status IN ('Accepted', 'Selected')) as accepted_count
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE vp.club_id IN ({ph})
        ORDER BY CASE WHEN COALESCE(vp.approval_status, 'Approved') = 'Pending Approval' THEN 0 ELSE 1 END, vp.created_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    conn.close()
    return render_template('president_positions.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='positions', requirements=requirements)


@app.route('/president/requirements/<int:pos_id>/review', methods=['POST'])
def president_review_requirement(pos_id):
    """President Approves, Rejects, or Forwards a club requirement to Faculty Admin."""
    admin, assigned_clubs, _, _ = get_current_president()
    if not admin:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    action = request.form.get('action', '').strip()  # Approve, Reject, ForwardFaculty
    notes = request.form.get('review_notes', '').strip()
    conn = get_db_connection()
    vp = conn.execute("SELECT vp.*, c.name as club_name FROM volunteer_positions vp JOIN clubs c ON vp.club_id = c.id WHERE vp.id = ?", (pos_id,)).fetchone()
    if vp and vp['club_id'] in assigned_club_ids:
        if action == 'Approve':
            conn.execute("UPDATE volunteer_positions SET approval_status = 'Approved', status = 'Open', reviewed_by_admin_id = ?, review_notes = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                         (admin['id'], notes or 'Approved by President', pos_id))
            if vp['published_by_admin_id']:
                conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'Requirement Approved by President!', ?, 'success', '/secretary/volunteer-requirements')",
                             (vp['published_by_admin_id'], vp['club_id'], f"President {admin['full_name']} approved '{vp['title']}' ({vp['club_name']})."))
            for st in conn.execute("SELECT id FROM students").fetchall():
                conn.execute("INSERT INTO notifications (student_id, club_id, title, message, type, link) VALUES (?, ?, ?, ?, 'info', '/student/requirements')",
                             (st['id'], vp['club_id'], f"New {vp['position_type']} Opening: {vp['club_name']}", f"{vp['title']} is now accepting applications."))
            flash(f"Requirement '{vp['title']}' approved & published for {vp['club_name']}!", "success")
        elif action == 'ForwardFaculty':
            conn.execute("UPDATE volunteer_positions SET approval_status = 'Pending Approval', forwarded_to_role = 'Faculty Admin', status = 'Draft', review_notes = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                         (notes or 'Forwarded by President', pos_id))
            for fa in conn.execute("SELECT id FROM admins WHERE role = 'Faculty Admin' AND status = 'Active'").fetchall():
                conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'Requirement Forwarded by President', ?, 'info', '/admin/requirements')",
                             (fa['id'], vp['club_id'], f"President forwarded '{vp['title']}' for {vp['club_name']} to Faculty Admin."))
            flash(f"Requirement '{vp['title']}' forwarded to Faculty Admin!", "info")
        elif action == 'Reject':
            conn.execute("UPDATE volunteer_positions SET approval_status = 'Rejected', status = 'Closed', reviewed_by_admin_id = ?, review_notes = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                         (admin['id'], notes or 'Rejected by President', pos_id))
            flash("Requirement rejected.", "info")
        conn.commit()
    conn.close()
    return redirect(url_for('president_positions'))


@app.route('/president/secretary-applications')
def president_secretary_applications():
    """President reviews Secretary Applications strictly scoped to their assigned club(s) and approver ID."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_president()
    if not admin or not active_club:
        return redirect(url_for('unified_login'))
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    status_filter = request.args.get('status', 'All').strip()
    conn = get_db_connection()
    q = f"""
        SELECT va.*, s.name as student_name, s.roll_no as student_code, s.email as student_email,
               s.department as student_dept, s.year as student_year, s.profile_picture as student_photo,
               COALESCE(NULLIF(va.resume_path, ''), s.resume_url) as effective_resume_path,
               c.name as club_name, COALESCE(vp.title, va.preferred_position, 'Secretary') as req_title
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') = 'Secretary'
          AND COALESCE(NULLIF(TRIM(va.approving_authority_role), ''), 'President') = 'President'
          AND (va.assigned_approver_id = ? OR va.assigned_approver_id IS NULL)
    """
    params = list(scoped_ids) + [admin['id']]
    if status_filter and status_filter != 'All':
        if status_filter == 'Pending':
            q += " AND va.status IN ('Pending', 'Submitted', 'Under Review')"
        elif status_filter in ('Accepted', 'Shortlisted'):
            q += " AND va.status IN ('Accepted', 'Shortlisted')"
        else:
            q += " AND va.status = ?"
            params.append(status_filter)
    q += " ORDER BY va.applied_at DESC"
    applications = conn.execute(q, params).fetchall() if scoped_ids else []
    conn.close()
    return render_template('president_secretary_applications.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count,
                           active_page='secretary_apps', applications=applications, status_filter=status_filter)


@app.route('/president/secretary-applications/<int:app_id>/decision', methods=['POST'])
def president_secretary_decision(app_id):
    admin, assigned_clubs, _, _ = get_current_president()
    if not admin:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    decision = request.form.get('decision', '').strip()
    remarks = request.form.get('remarks', '').strip()

    conn = get_db_connection()
    app_rec = conn.execute("""
        SELECT va.*, c.name as club_name
        FROM volunteer_applications va
        JOIN clubs c ON va.club_id = c.id
        WHERE va.id = ? AND va.applied_position = 'Secretary'
    """, (app_id,)).fetchone()
    if not app_rec or app_rec['club_id'] not in assigned_club_ids or (app_rec['assigned_approver_id'] and app_rec['assigned_approver_id'] != admin['id']):
        conn.close()
        flash("Unauthorized: Secretary application not found for your assigned club.", "danger")
        return redirect(url_for('president_secretary_applications')), 403

    student = conn.execute("SELECT * FROM students WHERE id = ?", (app_rec['student_id'],)).fetchone()
    if is_self_application(admin, student):
        conn.close()
        flash("Security Rule: You cannot approve or reject your own application.", "danger")
        return redirect(url_for('president_secretary_applications')), 403
    if decision == 'Accept':
        shortlist_note = remarks or 'Shortlisted for interview by Club President'
        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Accepted', final_decision = 'Shortlisted', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?, assigned_approver_id = COALESCE(assigned_approver_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (shortlist_note, admin['full_name'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Accepted', shortlist_note, 'Club President', admin['id'])
        conn.execute("""
            INSERT INTO notifications (student_id, club_id, title, message, type, link)
            VALUES (?, ?, 'Secretary Application Shortlisted!', ?, 'success', '/my-applications')
        """, (student['id'], app_rec['club_id'], f"Congratulations! Your Secretary application ({app_rec['application_code'] or app_id}) for {app_rec['club_name']} has been shortlisted for the next stage. {shortlist_note}"))
        flash(f"Shortlisted {student['name']} for Club Secretary ({app_rec['club_name']})! You can now schedule their interview.", "success")
    elif decision == 'Pending':
        pend_note = remarks or 'Marked Pending Review'
        conn.execute("""
            UPDATE volunteer_applications SET status = 'Pending', final_decision = 'Pending', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?, assigned_approver_id = COALESCE(assigned_approver_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (pend_note, admin['full_name'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Pending', pend_note, 'Club President', admin['id'])
        conn.execute("INSERT INTO notifications (student_id, club_id, title, message, type, link) VALUES (?, ?, 'Secretary Application Status: Pending', ?, 'info', '/my-applications')",
                     (student['id'], app_rec['club_id'], f"Your Secretary application for {app_rec['club_name']} is Pending review. {pend_note}"))
        flash("Secretary application marked Pending.", "info")
    elif decision == 'Reject':
        rej_note = remarks or 'Not selected'
        conn.execute("""
            UPDATE volunteer_applications SET status = 'Rejected', final_decision = 'Rejected', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?, assigned_approver_id = COALESCE(assigned_approver_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP, result_published_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (rej_note, admin['full_name'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Rejected', rej_note, 'Club President', admin['id'])
        conn.execute("INSERT INTO notifications (student_id, club_id, title, message, type, link) VALUES (?, ?, 'Secretary Application Update', ?, 'warning', '/my-applications')",
                     (student['id'], app_rec['club_id'], f"Your Secretary application for {app_rec['club_name']} has been rejected. Remarks: {rej_note}"))
        flash("Secretary application rejected.", "info")

    conn.commit()
    conn.close()
    return redirect(url_for('president_secretary_applications'))


@app.route('/president/events', methods=['GET', 'POST'])
def president_events():
    """President views approved event & budget details and can propose club events to Faculty Admin."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_president()
    if not admin:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()

    if request.method == 'POST':
        target_club_id = request.form.get('club_id', type=int) or (filtered_club['id'] if filtered_club else active_club['id'])
        if target_club_id not in assigned_club_ids:
            conn.close()
            flash("Unauthorized club selection.", "danger")
            return redirect(url_for('president_events')), 403
        target_club = conn.execute("SELECT name FROM clubs WHERE id = ?", (target_club_id,)).fetchone()
        title = request.form.get('title', '').strip()
        description = request.form.get('description', '').strip()
        date = request.form.get('date', '').strip()
        venue = request.form.get('venue', '').strip()
        expected_p = request.form.get('expected_participants', type=int) or 50
        food = float(request.form.get('food_budget') or 0)
        decor = float(request.form.get('decoration_budget') or 0)
        tech = float(request.form.get('technical_budget') or 0)
        other = float(request.form.get('other_expenses') or 0)
        total_est = food + decor + tech + other
        if title and date and venue:
            conn.execute("""
                INSERT INTO events (
                    club_id, title, description, date, venue, expected_participants, capacity,
                    food_budget, decoration_budget, technical_budget, other_expenses, total_estimated_cost,
                    status, faculty_status, submitted_by_role, submitted_by_admin_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending Approval', 'Pending Faculty Approval', 'Club President', ?)
            """, (target_club_id, title, description, date, venue, expected_p, expected_p, food, decor, tech, other, total_est, admin['id']))
            for fa in conn.execute("SELECT id FROM admins WHERE role = 'Faculty Admin' AND status = 'Active'").fetchall():
                conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'New Event Proposal from President', ?, 'info', '/admin/events')",
                             (fa['id'], target_club_id, f"President proposed '{title}' for {target_club['name']} (Total Cost: INR {total_est:,.0f})."))
            conn.commit()
            flash(f"Event proposal '{title}' for {target_club['name']} sent to Faculty Admin!", "success")
            conn.close()
            return redirect(url_for('president_events', club_id=club_filter))

    events_list = conn.execute(f"SELECT e.*, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id WHERE e.club_id IN ({ph}) ORDER BY e.created_at DESC", scoped_ids).fetchall() if scoped_ids else []
    conn.close()
    return render_template('president_events.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count,
                           active_page='events', events_list=events_list)


@app.route('/president/instructions', methods=['GET', 'POST'])
def president_instructions():
    """President sends instructions to Secretary, Coordinators, Volunteers AND views Faculty Admin instructions."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_president()
    if not admin:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()
    if request.method == 'POST':
        target_club_id = request.form.get('club_id', type=int) or (filtered_club['id'] if filtered_club else active_club['id'])
        if target_club_id not in assigned_club_ids:
            conn.close()
            flash("Unauthorized club selection.", "danger")
            return redirect(url_for('president_instructions')), 403
        target_role = request.form.get('target_role', 'All').strip()
        title = request.form.get('title', '').strip()
        inst_text = request.form.get('instructions', '').strip()
        if title and inst_text:
            conn.execute("""
                INSERT INTO president_instructions (president_admin_id, club_id, target_role, title, instructions)
                VALUES (?, ?, ?, ?, ?)
            """, (admin['id'], target_club_id, target_role, title, inst_text))
            if target_role in ('Club Secretary', 'All'):
                for sc in conn.execute("""
                    SELECT DISTINCT id FROM admins
                    WHERE status = 'Active' AND role IN ('Club Secretary', 'Secretary')
                      AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'Secretary') OR id IN (SELECT secretary_id FROM secretary_club_assignments WHERE club_id = ?))
                """, (target_club_id, target_club_id, target_club_id)).fetchall():
                    conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type) VALUES (?, ?, ?, ?, 'info')",
                                 (sc['id'], target_club_id, f"President Instruction: {title}", inst_text))
            if target_role in ('Club Coordinator', 'All'):
                for co in conn.execute("""
                    SELECT DISTINCT id FROM admins
                    WHERE status = 'Active' AND role IN ('Club Coordinator', 'Coordinator')
                      AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'Coordinator'))
                """, (target_club_id, target_club_id)).fetchall():
                    conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type) VALUES (?, ?, ?, ?, 'info')",
                                 (co['id'], target_club_id, f"President Instruction: {title}", inst_text))
            if target_role in ('Volunteer', 'All'):
                for st in conn.execute("SELECT DISTINCT student_id FROM volunteer_applications WHERE club_id = ? AND status IN ('Accepted', 'Selected')", (target_club_id,)).fetchall():
                    conn.execute("INSERT INTO notifications (student_id, club_id, title, message, type) VALUES (?, ?, ?, ?, 'info')",
                                 (st['student_id'], target_club_id, f"President Instruction: {title}", inst_text))
            conn.commit()
            flash(f"Instruction dispatched to {target_role}!", "success")
        conn.close()
        return redirect(url_for('president_instructions', club_id=club_filter))

    sent_instructions = conn.execute(f"SELECT pi.*, c.name as club_name FROM president_instructions pi JOIN clubs c ON pi.club_id = c.id WHERE pi.club_id IN ({ph}) ORDER BY pi.created_at DESC", scoped_ids).fetchall() if scoped_ids else []
    faculty_instructions = conn.execute(f"""
        SELECT fi.*, a.full_name as sender_name, c.name as club_name
        FROM faculty_instructions fi
        JOIN admins a ON fi.sender_admin_id = a.id
        LEFT JOIN clubs c ON fi.target_club_id = c.id
        WHERE fi.target_role IN ('Club President', 'All Club Members') AND (fi.target_club_id IS NULL OR fi.target_club_id IN ({ph}))
        ORDER BY fi.created_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    conn.close()
    return render_template('president_instructions.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='instructions',
                           sent_instructions=sent_instructions, faculty_instructions=faculty_instructions)


@app.route('/president/notifications')
def president_notifications():
    admin, assigned_clubs, active_club, unread_notif_count = get_current_president()
    if not admin:
        return redirect(url_for('unified_login'))
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    conn = get_db_connection()
    if filtered_club:
        notifs = conn.execute("SELECT * FROM notifications WHERE admin_id = ? AND (club_id = ? OR club_id IS NULL) ORDER BY created_at DESC LIMIT 40", (admin['id'], filtered_club['id'])).fetchall()
    else:
        notifs = conn.execute("SELECT * FROM notifications WHERE admin_id = ? ORDER BY created_at DESC LIMIT 40", (admin['id'],)).fetchall()
    conn.close()
    return render_template('president_notifications.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count,
                           active_page='notifications', notifs=notifs)


@app.route('/president/notifications/read-all', methods=['POST'])
def president_mark_all_notifs_read():
    admin, _, _, _ = get_current_president()
    if admin:
        conn = get_db_connection()
        conn.execute("UPDATE notifications SET is_read = 1 WHERE admin_id = ?", (admin['id'],))
        conn.commit()
        conn.close()
    return redirect(url_for('president_notifications'))


@app.route('/secretary/appoint-coordinator', methods=['POST'])
def appoint_coordinator():
    """Restricted: Only Club President or Faculty Admin can appoint Coordinators."""
    if session.get('admin_role') not in ['Club President', 'Faculty Admin']:
        flash("Unauthorized: Only Club President or Faculty Admin can appoint Coordinators.", "danger")
        return redirect(url_for('secretary_dashboard'))

    club_id = request.form.get('club_id', type=int) or session.get('assigned_club_id', 2)
    student_id = request.form.get('student_id')
    username = request.form.get('username')
    password = request.form.get('password')
    domain = request.form.get('domain', 'Technical')

    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    if not student:
        conn.close()
        flash("Selected student not found.", "danger")
        return redirect(url_for('secretary_dashboard'))

    cur = conn.cursor()
    cur.execute("""
        INSERT INTO admins (username, password, full_name, email, role, assigned_club_id, status, appointed_by)
        VALUES (?, ?, ?, ?, 'Club Coordinator', ?, 'Active', ?)
    """, (username, generate_password_hash(password if password else 'coord123'),
          f"{student['name']} ({domain} Lead)", student['email'], club_id, session.get('admin_id')))
    new_coord_id = cur.lastrowid
    conn.execute("""
        INSERT OR IGNORE INTO authority_club_assignments (admin_id, club_id, role, is_primary)
        VALUES (?, ?, 'Coordinator', 1)
    """, (new_coord_id, club_id))

    conn.execute("""
        INSERT INTO audit_logs (actor_name, actor_role, action, details)
        VALUES (?, 'Club Secretary', 'Appointed Coordinator', ?)
    """, (session.get('admin_name'), f"Appointed {student['name']} as {domain} Coordinator"))

    conn.commit()
    conn.close()
    flash(f"Coordinator {student['name']} ({domain}) appointed successfully!", "success")
    return redirect(url_for('secretary_dashboard'))


# -------------------------------------------------------------
# 5. HIERARCHY LEVEL D: CLUB COORDINATOR PORTAL (REDESIGNED)
# -------------------------------------------------------------

def get_current_coordinator():
    admin_id = session.get('admin_id')
    if not admin_id or session.get('admin_role') not in ['Club Coordinator', 'Coordinator']:
        return None, [], None, 0
    conn = get_db_connection()
    admin = conn.execute("SELECT * FROM admins WHERE id = ? AND status = 'Active'", (admin_id,)).fetchone()
    if not admin or admin['role'] not in ['Club Coordinator', 'Coordinator']:
        conn.close()
        return None, [], None, 0
    assigned_clubs = get_authority_clubs(conn, admin)
    if not assigned_clubs:
        conn.close()
        return None, [], None, 0
    active_club = assigned_clubs[0]
    unread_n = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    unread_m = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    conn.close()
    return admin, assigned_clubs, active_club, unread_n + unread_m


def log_app_history(conn, application_id, status, remarks, changed_by_role, changed_by_id=None):
    conn.execute("""
        INSERT INTO application_status_history (application_id, status, remarks, changed_by_role, changed_by_id)
        VALUES (?, ?, ?, ?, ?)
    """, (application_id, status, remarks, changed_by_role, changed_by_id))


@app.route('/coordinator/dashboard')
def coordinator_dashboard():
    admin, assigned_clubs, active_club, unread_notif_count = get_current_coordinator()
    if not admin or not active_club:
        flash("Access Denied: Requires active Club Coordinator credentials.", "danger")
        return redirect(url_for('unified_login'))

    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()
    leaders = resolve_club_leadership(conn, filtered_club or active_club)
    la = conn.execute("SELECT responsibility FROM leadership_appointments WHERE admin_id = ? AND status = 'Active' ORDER BY id DESC LIMIT 1", (admin['id'],)).fetchone()
    active_responsibility = (la['responsibility'] if la and la['responsibility'] else f"Volunteer Recruitment, Requirement Tracking & Event Operations for {club_scope_label}")

    vol_filter = f"""
        club_id IN ({ph})
        AND COALESCE(NULLIF(TRIM(applied_position), ''), 'Volunteer') IN ('Volunteer', 'Club Volunteer')
        AND COALESCE(NULLIF(TRIM(approving_authority_role), ''), 'Coordinator') = 'Coordinator'
        AND (assigned_approver_id = ? OR (assigned_approver_id IS NULL AND (coordinator_id = ? OR coordinator_id IS NULL)))
    """
    aid = admin['id']
    base_params = list(scoped_ids) + [aid, aid]
    total_volunteers = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE {vol_filter} AND status IN ('Accepted', 'Selected')", base_params).fetchone()['cnt'] if scoped_ids else 0
    received_apps = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE {vol_filter}", base_params).fetchone()['cnt'] if scoped_ids else 0
    pending_apps_cnt = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE {vol_filter} AND status IN ('Pending', 'Submitted', 'Under Review')", base_params).fetchone()['cnt'] if scoped_ids else 0
    accepted_apps_cnt = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE {vol_filter} AND status IN ('Accepted', 'Shortlisted', 'Interview Scheduled', 'Selected')", base_params).fetchone()['cnt'] if scoped_ids else 0
    rejected_apps_cnt = conn.execute(f"SELECT COUNT(*) as cnt FROM volunteer_applications WHERE {vol_filter} AND status = 'Rejected'", base_params).fetchone()['cnt'] if scoped_ids else 0

    recent_applications = conn.execute(f"""
        SELECT va.*, s.name as student_name, s.roll_no as student_code, s.department as student_dept, s.year as student_year,
               c.name as club_name, COALESCE(vp.title, va.preferred_position, 'Volunteer') as position_title
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') IN ('Volunteer', 'Club Volunteer')
          AND COALESCE(NULLIF(TRIM(va.approving_authority_role), ''), 'Coordinator') = 'Coordinator'
          AND (va.assigned_approver_id = ? OR (va.assigned_approver_id IS NULL AND (va.coordinator_id = ? OR va.coordinator_id IS NULL)))
        ORDER BY CASE WHEN va.status IN ('Pending', 'Submitted', 'Under Review') THEN 0 ELSE 1 END, va.applied_at DESC
        LIMIT 8
    """, base_params).fetchall() if scoped_ids else []

    accepted_students = conn.execute(f"""
        SELECT va.*, s.id as sid, s.name as student_name, s.roll_no as student_code, s.department as student_dept, s.year as student_year,
               c.name as club_name, COALESCE(vp.title, va.preferred_position, 'Volunteer') as position_title
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') IN ('Volunteer', 'Club Volunteer')
          AND va.status IN ('Accepted', 'Shortlisted', 'Interview Scheduled', 'Selected')
        ORDER BY COALESCE(va.result_published_at, va.evaluated_at, va.applied_at) DESC
        LIMIT 8
    """, scoped_ids).fetchall() if scoped_ids else []

    upcoming_interviews = conn.execute(f"""
        SELECT ai.*, s.name as student_name, s.roll_no as student_code, c.name as club_name
        FROM application_interviews ai
        JOIN students s ON ai.student_id = s.id
        JOIN clubs c ON ai.club_id = c.id
        JOIN volunteer_applications va ON ai.application_id = va.id
        WHERE ai.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') IN ('Volunteer', 'Club Volunteer')
          AND ai.status IN ('Scheduled', 'Rescheduled')
        ORDER BY ai.interview_date ASC, ai.start_time ASC
        LIMIT 6
    """, scoped_ids).fetchall() if scoped_ids else []

    new_requirements = conn.execute(f"""
        SELECT vp.*, c.name as club_name,
               COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Club Leadership') as creator_name,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id) as applied_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status IN ('Accepted', 'Selected')) as accepted_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status = 'Rejected') as rejected_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status IN ('Pending', 'Submitted', 'Under Review')) as pending_count
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE vp.club_id IN ({ph})
        ORDER BY vp.created_at DESC LIMIT 8
    """, scoped_ids).fetchall() if scoped_ids else []
    upcoming_events = conn.execute(f"SELECT e.*, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id WHERE e.club_id IN ({ph}) ORDER BY e.date DESC LIMIT 6", scoped_ids).fetchall() if scoped_ids else []
    events_count = conn.execute(f"SELECT COUNT(*) as cnt FROM events WHERE club_id IN ({ph})", scoped_ids).fetchone()['cnt'] if scoped_ids else 0
    if filtered_club:
        recent_notifs = conn.execute("SELECT * FROM notifications WHERE admin_id = ? AND (club_id = ? OR club_id IS NULL) ORDER BY created_at DESC LIMIT 6", (admin['id'], filtered_club['id'])).fetchall()
    else:
        recent_notifs = conn.execute("SELECT * FROM notifications WHERE admin_id = ? ORDER BY created_at DESC LIMIT 6", (admin['id'],)).fetchall()

    instructions = conn.execute(f"""
        SELECT * FROM (
            SELECT 'Faculty Admin' as sender_role, fi.title, fi.instruction_text as body, fi.created_at as created_at, COALESCE(c.name, 'All Assigned Clubs') as club_name
            FROM faculty_instructions fi
            LEFT JOIN clubs c ON fi.target_club_id = c.id
            WHERE fi.target_role IN ('Club Coordinator', 'All Club Members') AND (fi.target_club_id IS NULL OR fi.target_club_id IN ({ph}))
            UNION ALL
            SELECT 'Club President' as sender_role, pi.title, pi.instructions as body, pi.created_at as created_at, c.name as club_name
            FROM president_instructions pi
            JOIN clubs c ON pi.club_id = c.id
            WHERE pi.club_id IN ({ph}) AND pi.target_role IN ('Club Coordinator', 'All')
            UNION ALL
            SELECT 'Club Secretary' as sender_role, COALESCE(si.event_name, 'Task') as title, si.instructions as body, si.created_at as created_at, c.name as club_name
            FROM secretary_instructions si
            JOIN clubs c ON si.club_id = c.id
            WHERE si.club_id IN ({ph})
        ) ORDER BY created_at DESC LIMIT 8
    """, scoped_ids + scoped_ids + scoped_ids).fetchall() if scoped_ids else []
    conn.close()

    return render_template('coordinator_dashboard.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count, active_page='dashboard',
                           president_name=leaders['president_name'],
                           secretary_name=leaders['secretary_name'],
                           coordinator_names=leaders['coordinator_names'],
                           active_responsibility=active_responsibility,
                           total_volunteers=total_volunteers, received_apps=received_apps,
                           pending_apps_cnt=pending_apps_cnt, accepted_apps_cnt=accepted_apps_cnt,
                           rejected_apps_cnt=rejected_apps_cnt,
                           recent_applications=recent_applications, accepted_students=accepted_students,
                           upcoming_interviews=upcoming_interviews,
                           events_count=events_count, recent_notifs=recent_notifs,
                           new_requirements=new_requirements, upcoming_events=upcoming_events, instructions=instructions)


@app.route('/coordinator/volunteer-requirements', methods=['GET', 'POST'])
@app.route('/coordinator/requirements', methods=['GET', 'POST'])
def coordinator_requirements():
    """Coordinator Volunteer Requirements Management + Internal Coordinator/Staffing Request Submission to Secretary."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_coordinator()
    if not admin or not active_club:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()

    if request.method == 'POST':
        target_club_id = request.form.get('club_id', type=int) or (filtered_club['id'] if filtered_club else active_club['id'])
        if target_club_id not in assigned_club_ids:
            conn.close()
            flash("Unauthorized club selection.", "danger")
            return redirect(url_for('coordinator_requirements')), 403
        target_club = conn.execute("SELECT * FROM clubs WHERE id = ?", (target_club_id,)).fetchone()
        req_mode = request.form.get('req_mode', 'volunteer').strip()  # 'volunteer' (direct publish) or 'to_secretary' (needs Secretary approval)
        title = request.form.get('title', '').strip()
        members_required = max(1, request.form.get('members_required', type=int) or 5)
        skills_required = request.form.get('skills_required', '').strip()
        eligibility = request.form.get('eligibility', 'Open to all eligible VIT students').strip()
        responsibilities = request.form.get('responsibilities', '').strip()
        deadline = request.form.get('deadline', '').strip()
        position_type = request.form.get('position_type', 'Volunteer').strip()
        if position_type not in ('Volunteer', 'Coordinator'):
            position_type = 'Volunteer'

        if not title:
            flash("Requirement role/title is required.", "danger")
        elif req_mode == 'to_secretary':
            conn.execute("""
                INSERT INTO volunteer_positions (
                    club_id, coordinator_id, published_by_admin_id, published_by_role, created_by_name,
                    position_type, eligibility, recruitment_title, title, responsibilities, skills_required,
                    members_required, vacancies, required_campus, opening_date, deadline,
                    status, approval_status, forwarded_to_role
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, date('now'), ?, 'Draft', 'Pending Approval', 'Club Secretary')
            """, (target_club_id, admin['id'], admin['id'], admin['role'], admin['full_name'],
                  position_type, eligibility, f"{title} ({position_type})", title, responsibilities,
                  skills_required, members_required, members_required, target_club['campus'] or 'VIT Bibwewadi', deadline))
            for sc in conn.execute("""
                SELECT DISTINCT id FROM admins
                WHERE status = 'Active' AND role IN ('Club Secretary', 'Secretary')
                  AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'Secretary') OR id IN (SELECT secretary_id FROM secretary_club_assignments WHERE club_id = ?))
            """, (target_club_id, target_club_id, target_club_id)).fetchall():
                conn.execute("""
                    INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                    VALUES (?, ?, ?, ?, 'info', '/secretary/volunteer-requirements')
                """, (sc['id'], target_club_id, f"New Requirement Request from Coordinator {admin['full_name']}",
                      f"{admin['full_name']} submitted '{title}' for {target_club['name']} ({members_required} {position_type}s) for approval."))
            conn.commit()
            flash(f"Requirement '{title}' for {target_club['name']} submitted to Club Secretary for approval!", "success")
        else:
            # Direct Volunteer Requirement published to Student Dashboard & monitored by Secretary
            conn.execute("""
                INSERT INTO volunteer_positions (
                    club_id, coordinator_id, published_by_admin_id, published_by_role, created_by_name,
                    position_type, eligibility, recruitment_title, title, responsibilities, skills_required,
                    members_required, vacancies, required_campus, opening_date, deadline,
                    status, approval_status
                ) VALUES (?, ?, ?, ?, ?, 'Volunteer', ?, ?, ?, ?, ?, ?, ?, ?, date('now'), ?, 'Open', 'Approved')
            """, (target_club_id, admin['id'], admin['id'], admin['role'], admin['full_name'],
                  eligibility, f"{title} (Volunteer)", title, responsibilities, skills_required,
                  members_required, members_required, target_club['campus'] or 'VIT Bibwewadi', deadline))
            for st in conn.execute("SELECT id FROM students").fetchall():
                conn.execute("""
                    INSERT INTO notifications (student_id, club_id, title, message, type, link)
                    VALUES (?, ?, ?, ?, 'info', '/student/requirements')
                """, (st['id'], target_club_id, f"New Volunteer Requirement: {target_club['name']}",
                      f"{target_club['name']} needs {members_required} Volunteer(s) for '{title}'."))
            for sc in conn.execute("""
                SELECT DISTINCT id FROM admins
                WHERE status = 'Active' AND role IN ('Club Secretary', 'Secretary')
                  AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'Secretary') OR id IN (SELECT secretary_id FROM secretary_club_assignments WHERE club_id = ?))
            """, (target_club_id, target_club_id, target_club_id)).fetchall():
                conn.execute("""
                    INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                    VALUES (?, ?, ?, ?, 'info', '/secretary/volunteer-requirements')
                """, (sc['id'], target_club_id, f"Volunteer Requirement Published ({target_club['name']})",
                      f"Coordinator {admin['full_name']} published '{title}' ({members_required} volunteers)."))
            conn.commit()
            flash(f"Volunteer requirement '{title}' for {target_club['name']} published to Student Dashboard!", "success")
        conn.close()
        return redirect(url_for('coordinator_requirements', club_id=club_filter))

    requirements = conn.execute(f"""
        SELECT vp.*, c.name as club_name,
               COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Club Leadership') as creator_name,
               COALESCE(vp.members_required, vp.vacancies, 5) as total_vacancies,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id) as applied_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status IN ('Accepted', 'Selected')) as accepted_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status = 'Rejected') as rejected_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status IN ('Pending', 'Submitted', 'Under Review')) as pending_count
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE vp.club_id IN ({ph})
        ORDER BY vp.created_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    conn.close()
    return render_template('coordinator_requirements.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count,
                           active_page='requirements', requirements=requirements)


@app.route('/coordinator/requirements/<int:pos_id>/edit', methods=['POST'])
def coordinator_edit_requirement(pos_id):
    admin, assigned_clubs, _, _ = get_current_coordinator()
    if not admin:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    conn = get_db_connection()
    vp = conn.execute("SELECT * FROM volunteer_positions WHERE id = ?", (pos_id,)).fetchone()
    if vp and vp['club_id'] in assigned_club_ids and (vp['coordinator_id'] == admin['id'] or vp['published_by_admin_id'] == admin['id']):
        title = request.form.get('title', vp['title']).strip()
        members_req = max(1, request.form.get('members_required', type=int) or vp['members_required'] or 5)
        skills = request.form.get('skills_required', vp['skills_required'] or '').strip()
        elig = request.form.get('eligibility', vp['eligibility'] or '').strip()
        resp = request.form.get('responsibilities', vp['responsibilities'] or '').strip()
        deadline = request.form.get('deadline', vp['deadline'] or '').strip()
        accepted_cnt = conn.execute("SELECT COUNT(*) as c FROM volunteer_applications WHERE position_id = ? AND status IN ('Accepted', 'Selected')", (pos_id,)).fetchone()['c']
        rem = max(0, members_req - accepted_cnt)
        conn.execute("""
            UPDATE volunteer_positions
            SET title = ?, recruitment_title = ?, members_required = ?, vacancies = ?,
                skills_required = ?, eligibility = ?, responsibilities = ?, deadline = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (title, f"{title} ({vp['position_type'] or 'Volunteer'})", members_req, rem, skills, elig, resp, deadline, pos_id))
        conn.commit()
        flash(f"Requirement '{title}' updated!", "success")
    else:
        flash("You can only edit requirements you created.", "danger")
    conn.close()
    return redirect(url_for('coordinator_requirements'))


@app.route('/coordinator/requirements/<int:pos_id>/delete', methods=['POST'])
def coordinator_delete_requirement(pos_id):
    admin, assigned_clubs, _, _ = get_current_coordinator()
    if not admin:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    conn = get_db_connection()
    vp = conn.execute("SELECT * FROM volunteer_positions WHERE id = ?", (pos_id,)).fetchone()
    if vp and vp['club_id'] in assigned_club_ids and (vp['coordinator_id'] == admin['id'] or vp['published_by_admin_id'] == admin['id']):
        conn.execute("UPDATE volunteer_applications SET position_id = NULL WHERE position_id = ?", (pos_id,))
        conn.execute("DELETE FROM volunteer_positions WHERE id = ?", (pos_id,))
        conn.commit()
        flash("Requirement deleted.", "info")
    else:
        flash("You can only delete requirements you created.", "danger")
    conn.close()
    return redirect(url_for('coordinator_requirements'))


@app.route('/coordinator/applications')
def coordinator_applications():
    """Coordinator Received Volunteer Applications scoped to assigned club(s), authority level, and approver ID."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_coordinator()
    if not admin or not active_club:
        return redirect(url_for('unified_login'))
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    status_filter = request.args.get('status', 'All').strip()
    conn = get_db_connection()
    q = f"""
        SELECT va.*, s.name as student_name, s.roll_no as student_code, s.email, s.phone,
               s.department as student_dept, s.year as student_year, s.profile_picture as student_photo,
               COALESCE(NULLIF(va.resume_path, ''), s.resume_url) as effective_resume_path,
               COALESCE(vp.title, va.preferred_position, 'Volunteer') as position_title,
               c.name as club_name
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') IN ('Volunteer', 'Club Volunteer')
          AND COALESCE(NULLIF(TRIM(va.approving_authority_role), ''), 'Coordinator') = 'Coordinator'
          AND (va.assigned_approver_id = ? OR (va.assigned_approver_id IS NULL AND (va.coordinator_id = ? OR va.coordinator_id IS NULL)))
    """
    params = list(scoped_ids) + [admin['id'], admin['id']]
    if status_filter and status_filter != 'All':
        if status_filter == 'Pending':
            q += " AND va.status IN ('Pending', 'Submitted', 'Under Review')"
        elif status_filter in ('Accepted', 'Shortlisted'):
            q += " AND va.status IN ('Accepted', 'Shortlisted')"
        else:
            q += " AND va.status = ?"
            params.append(status_filter)
    q += " ORDER BY va.applied_at DESC"
    applications = conn.execute(q, params).fetchall() if scoped_ids else []
    conn.close()
    return render_template('coordinator_applications.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count,
                           active_page='applications', applications=applications, status_filter=status_filter)


@app.route('/coordinator/applications/<int:app_id>')
def coordinator_application_detail(app_id):
    admin, assigned_clubs, active_club, unread_notif_count = get_current_coordinator()
    if not admin or not active_club:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    ph = ",".join("?" for _ in assigned_club_ids) if assigned_club_ids else "0"
    conn = get_db_connection()
    app_rec = conn.execute(f"""
        SELECT va.*, s.name as student_name, s.roll_no as student_code, s.email, s.phone,
               s.department as student_dept, s.year as student_year, s.profile_picture as student_photo,
               COALESCE(NULLIF(va.resume_path, ''), s.resume_url) as effective_resume_path,
               COALESCE(vp.title, va.preferred_position, 'Volunteer') as position_title, c.name as club_name
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        JOIN clubs c ON va.club_id = c.id
        WHERE va.id = ?
          AND va.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') IN ('Volunteer', 'Club Volunteer')
          AND COALESCE(NULLIF(TRIM(va.approving_authority_role), ''), 'Coordinator') = 'Coordinator'
          AND (va.assigned_approver_id = ? OR (va.assigned_approver_id IS NULL AND (va.coordinator_id = ? OR va.coordinator_id IS NULL)))
    """, [app_id] + assigned_club_ids + [admin['id'], admin['id']]).fetchone()
    if not app_rec:
        conn.close()
        flash("Unauthorized: Application not found for your assigned club or coordinator account.", "danger")
        return redirect(url_for('coordinator_applications')), 403

    if not app_rec['viewed_by_coordinator']:
        conn.execute("UPDATE volunteer_applications SET viewed_by_coordinator = 1, viewed_at = CURRENT_TIMESTAMP WHERE id = ?", (app_id,))
        conn.commit()
    conn.close()
    return render_template('coordinator_application_detail.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=active_club,
                           club_scope_label=format_club_scope_label(assigned_clubs),
                           unread_notif_count=unread_notif_count,
                           active_page='applications', app_rec=app_rec)


@app.route('/coordinator/applications/<int:app_id>/action', methods=['POST'])
def coordinator_application_action(app_id):
    """Coordinator sets Accept, Reject, Selected, or Pending status on assigned Volunteer Applications."""
    admin, assigned_clubs, _, _ = get_current_coordinator()
    if not admin:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    ph = ",".join("?" for _ in assigned_club_ids) if assigned_club_ids else "0"
    action = request.form.get('action', '').strip()
    remarks = request.form.get('remarks', '').strip()

    conn = get_db_connection()
    app_rec = conn.execute(f"""
        SELECT va.*, c.name as club_name
        FROM volunteer_applications va
        JOIN clubs c ON va.club_id = c.id
        WHERE va.id = ? AND va.club_id IN ({ph})
          AND COALESCE(NULLIF(TRIM(va.applied_position), ''), 'Volunteer') IN ('Volunteer', 'Club Volunteer')
          AND COALESCE(NULLIF(TRIM(va.approving_authority_role), ''), 'Coordinator') = 'Coordinator'
          AND (va.assigned_approver_id = ? OR (va.assigned_approver_id IS NULL AND (va.coordinator_id = ? OR va.coordinator_id IS NULL)))
    """, [app_id] + assigned_club_ids + [admin['id'], admin['id']]).fetchone()
    if not app_rec:
        conn.close()
        flash("Unauthorized: Coordinator can only manage Volunteer applications assigned to them for their club.", "danger")
        return redirect(url_for('coordinator_applications')), 403

    student = conn.execute("SELECT * FROM students WHERE id = ?", (app_rec['student_id'],)).fetchone()
    if is_self_application(admin, student):
        conn.close()
        flash("Security Rule: You cannot approve or reject your own application.", "danger")
        return redirect(url_for('coordinator_applications')), 403

    if action in ('Accept', 'Selected'):
        new_st = 'Selected' if action == 'Selected' else 'Accepted'
        shortlist_msg = remarks or ('Selected as Club Volunteer' if new_st == 'Selected' else 'Shortlisted for interview by Coordinator')
        conn.execute("""
            UPDATE volunteer_applications
            SET status = ?, final_decision = ?, coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?,
                assigned_approver_id = COALESCE(assigned_approver_id, ?),
                coordinator_id = COALESCE(coordinator_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP,
                result_published_at = CASE WHEN ? = 'Selected' THEN CURRENT_TIMESTAMP ELSE result_published_at END
            WHERE id = ?
        """, (new_st, 'Selected' if new_st == 'Selected' else 'Shortlisted', shortlist_msg,
              admin['full_name'], admin['id'], admin['id'], admin['id'], new_st, app_id))
        log_app_history(conn, app_id, new_st, shortlist_msg, 'Club Coordinator', admin['id'])
        if new_st == 'Selected':
            conn.execute("""
                INSERT INTO notifications (student_id, club_id, title, message, type, link)
                VALUES (?, ?, 'Congratulations! You are Selected!', ?, 'success', '/my-applications')
            """, (app_rec['student_id'], app_rec['club_id'], f"Congratulations! You have been selected for Volunteer in {app_rec['club_name']}. {shortlist_msg}"))
        else:
            conn.execute("""
                INSERT INTO notifications (student_id, club_id, title, message, type, link)
                VALUES (?, ?, 'Application Shortlisted!', ?, 'success', '/my-applications')
            """, (app_rec['student_id'], app_rec['club_id'], f"Congratulations! Your Volunteer application ({app_rec['application_code'] or app_id}) for {app_rec['club_name']} has been shortlisted for the next stage. {shortlist_msg}"))
        flash(f"Application {'SELECTED' if new_st == 'Selected' else 'SHORTLISTED (Accepted)'} for {app_rec['club_name']}! You can now schedule an interview.", "success")
    elif action == 'Reject':
        rej_note = remarks or 'Rejected by Coordinator'
        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Rejected', final_decision = 'Rejected', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?,
                assigned_approver_id = COALESCE(assigned_approver_id, ?),
                coordinator_id = COALESCE(coordinator_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP, result_published_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (rej_note, admin['full_name'], admin['id'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Rejected', rej_note, 'Club Coordinator', admin['id'])
        conn.execute("""
            INSERT INTO notifications (student_id, club_id, title, message, type, link)
            VALUES (?, ?, 'Volunteer Application Update', ?, 'warning', '/my-applications')
        """, (app_rec['student_id'], app_rec['club_id'], f"Your Volunteer application for {app_rec['club_name']} was REJECTED. Remarks: {rej_note}"))
        flash("Volunteer application rejected.", "info")
    elif action == 'Pending':
        pend_note = remarks or 'Marked Pending Review'
        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Pending', final_decision = 'Pending', coordinator_remarks = ?,
                evaluated_by = ?, evaluated_by_id = ?,
                assigned_approver_id = COALESCE(assigned_approver_id, ?),
                coordinator_id = COALESCE(coordinator_id, ?),
                evaluated_at = CURRENT_TIMESTAMP, decision_timestamp = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (pend_note, admin['full_name'], admin['id'], admin['id'], admin['id'], app_id))
        log_app_history(conn, app_id, 'Pending', pend_note, 'Club Coordinator', admin['id'])
        conn.execute("""
            INSERT INTO notifications (student_id, club_id, title, message, type, link)
            VALUES (?, ?, 'Application Status Updated to Pending', ?, 'info', '/my-applications')
        """, (app_rec['student_id'], app_rec['club_id'], f"Your Volunteer application for {app_rec['club_name']} is under review (Pending). {pend_note}"))
        flash("Application marked Pending review.", "info")

    if app_rec['position_id']:
        pos_row = conn.execute("SELECT members_required, vacancies FROM volunteer_positions WHERE id = ?", (app_rec['position_id'],)).fetchone()
        if pos_row:
            tot = pos_row['members_required'] or pos_row['vacancies'] or 5
            acc = conn.execute("SELECT COUNT(*) as c FROM volunteer_applications WHERE position_id = ? AND status IN ('Accepted', 'Selected')", (app_rec['position_id'],)).fetchone()['c']
            conn.execute("UPDATE volunteer_positions SET vacancies = ? WHERE id = ?", (max(0, tot - acc), app_rec['position_id']))

    conn.commit()
    conn.close()
    return redirect(url_for('coordinator_applications'))


@app.route('/coordinator/selected-students', methods=['GET', 'POST'])
def coordinator_selected_students():
    """Selected Volunteers Roster + Assign Responsibilities / Event Duties & Participation Tracking."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_coordinator()
    if not admin or not active_club:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()

    if request.method == 'POST':
        student_id = request.form.get('student_id', type=int)
        event_id = request.form.get('event_id', type=int)
        target_club_id = request.form.get('club_id', type=int)
        if not target_club_id and event_id:
            ev_club = conn.execute("SELECT club_id FROM events WHERE id = ?", (event_id,)).fetchone()
            if ev_club and ev_club['club_id'] in assigned_club_ids:
                target_club_id = ev_club['club_id']
        if not target_club_id and student_id:
            st_va = conn.execute(f"""
                SELECT club_id FROM volunteer_applications
                WHERE student_id = ? AND club_id IN ({ph}) AND status IN ('Accepted', 'Selected')
                ORDER BY id DESC LIMIT 1
            """, [student_id] + scoped_ids).fetchone() if scoped_ids else None
            if st_va:
                target_club_id = st_va['club_id']
        target_club_id = target_club_id or (filtered_club['id'] if filtered_club else active_club['id'])
        if target_club_id not in assigned_club_ids:
            conn.close()
            flash("Unauthorized club selection.", "danger")
            return redirect(url_for('coordinator_selected_students')), 403
        target_club = conn.execute("SELECT * FROM clubs WHERE id = ?", (target_club_id,)).fetchone()
        duty_title = request.form.get('duty_title', '').strip()
        instructions = request.form.get('instructions', '').strip()
        if student_id and duty_title:
            conn.execute("""
                INSERT INTO volunteer_duties (club_id, coordinator_id, student_id, event_id, duty_title, instructions, participation_status)
                VALUES (?, ?, ?, ?, ?, ?, 'Assigned')
            """, (target_club_id, admin['id'], student_id, event_id, duty_title, instructions))
            conn.execute("""
                INSERT INTO notifications (student_id, club_id, title, message, type)
                VALUES (?, ?, ?, ?, 'info')
            """, (student_id, target_club_id, f"New Duty Assigned: {duty_title}", f"[{target_club['name']}] {instructions or duty_title}"))
            conn.commit()
            flash("Volunteer duty & instructions assigned!", "success")
        conn.close()
        return redirect(url_for('coordinator_selected_students', club_id=club_filter))

    selected = conn.execute(f"""
        SELECT va.*, s.id as sid, s.name as student_name, s.roll_no as student_code, s.email, s.phone,
               s.department as student_dept, s.year as student_year, s.profile_picture as student_photo,
               c.name as club_name
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        WHERE va.club_id IN ({ph}) AND COALESCE(va.applied_position, 'Volunteer') = 'Volunteer' AND va.status IN ('Accepted', 'Selected')
        ORDER BY va.result_published_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    duties = conn.execute(f"""
        SELECT vd.*, s.name as student_name, e.title as event_title, c.name as club_name
        FROM volunteer_duties vd
        JOIN students s ON vd.student_id = s.id
        JOIN clubs c ON vd.club_id = c.id
        LEFT JOIN events e ON vd.event_id = e.id
        WHERE vd.club_id IN ({ph}) ORDER BY vd.assigned_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    events = conn.execute(f"SELECT e.id, e.title, e.club_id, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id WHERE e.club_id IN ({ph}) ORDER BY e.date DESC", scoped_ids).fetchall() if scoped_ids else []
    conn.close()
    return render_template('coordinator_selected_students.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count,
                           active_page='selected_students', selected=selected, duties=duties, events=events)


@app.route('/coordinator/duties/<int:duty_id>/status', methods=['POST'])
def coordinator_duty_status(duty_id):
    admin, assigned_clubs, _, _ = get_current_coordinator()
    if admin:
        assigned_club_ids = [c['id'] for c in assigned_clubs]
        ph = ",".join("?" for _ in assigned_club_ids) if assigned_club_ids else "0"
        st = request.form.get('participation_status', 'Completed')
        conn = get_db_connection()
        conn.execute(f"UPDATE volunteer_duties SET participation_status = ? WHERE id = ? AND club_id IN ({ph})", [st, duty_id] + assigned_club_ids)
        conn.commit()
        conn.close()
        flash("Volunteer participation status updated.", "success")
    return redirect(url_for('coordinator_selected_students'))


@app.route('/coordinator/events', methods=['GET', 'POST'])
def coordinator_events():
    """Coordinator Event Management: Create, edit, delete club events and submit progress reports."""
    admin, assigned_clubs, active_club, unread_notif_count = get_current_coordinator()
    if not admin or not active_club:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()
    if request.method == 'POST':
        action_type = request.form.get('action_type', 'progress').strip()
        if action_type == 'create':
            target_club_id = request.form.get('club_id', type=int) or (filtered_club['id'] if filtered_club else active_club['id'])
            if target_club_id not in assigned_club_ids:
                conn.close()
                flash("Unauthorized club selection.", "danger")
                return redirect(url_for('coordinator_events')), 403
            target_club = conn.execute("SELECT name FROM clubs WHERE id = ?", (target_club_id,)).fetchone()
            title = request.form.get('title', '').strip()
            category = request.form.get('category', 'Technical').strip()
            date = request.form.get('date', '').strip()
            time = request.form.get('time', '10:00 AM').strip()
            venue = request.form.get('venue', '').strip()
            description = request.form.get('description', '').strip()
            expected_p = max(10, request.form.get('expected_participants', type=int) or 50)
            if title and date and venue:
                conn.execute("""
                    INSERT INTO events (
                        club_id, title, category, description, date, time, venue,
                        expected_participants, capacity, status, faculty_status,
                        submitted_by_role, submitted_by_admin_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Upcoming', 'Pending Faculty Approval', ?, ?)
                """, (target_club_id, title, category, description, date, time, venue, expected_p, expected_p, admin['role'], admin['id']))
                for pr in conn.execute("""
                    SELECT DISTINCT id FROM admins
                    WHERE status = 'Active' AND role IN ('Club President', 'President')
                      AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'President'))
                """, (target_club_id, target_club_id)).fetchall():
                    conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'New Event Created by Coordinator', ?, 'info', '/president/events')",
                                 (pr['id'], target_club_id, f"Coordinator {admin['full_name']} added event '{title}' for {target_club['name']} on {date} at {venue}."))
                for fa in conn.execute("SELECT id FROM admins WHERE role = 'Faculty Admin' AND status = 'Active'").fetchall():
                    conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'New Event Proposal from Coordinator', ?, 'info', '/admin/events')",
                                 (fa['id'], target_club_id, f"{target_club['name']} Coordinator {admin['full_name']} scheduled '{title}' ({date})."))
                conn.commit()
                flash(f"Event '{title}' for {target_club['name']} created successfully!", "success")
            else:
                flash("Event Title, Date, and Venue are required.", "danger")
        else:
            event_id = request.form.get('event_id', type=int)
            progress = request.form.get('progress_report', '').strip()
            all_ph = ",".join("?" for _ in assigned_club_ids) if assigned_club_ids else "0"
            if event_id and progress and assigned_club_ids:
                conn.execute(f"UPDATE events SET progress_report = ? WHERE id = ? AND club_id IN ({all_ph})", [progress, event_id] + assigned_club_ids)
                conn.commit()
                flash("Event progress report updated!", "success")
        conn.close()
        return redirect(url_for('coordinator_events', club_id=club_filter))

    events = conn.execute(f"SELECT e.*, c.name as club_name FROM events e JOIN clubs c ON e.club_id = c.id WHERE e.club_id IN ({ph}) ORDER BY e.date DESC, e.id DESC", scoped_ids).fetchall() if scoped_ids else []
    conn.close()
    return render_template('coordinator_events.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count,
                           active_page='events', events=events)


@app.route('/coordinator/events/<int:event_id>/edit', methods=['POST'])
def coordinator_edit_event(event_id):
    admin, assigned_clubs, _, _ = get_current_coordinator()
    if not admin:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    all_ph = ",".join("?" for _ in assigned_club_ids) if assigned_club_ids else "0"
    title = request.form.get('title', '').strip()
    category = request.form.get('category', 'Technical').strip()
    date = request.form.get('date', '').strip()
    time = request.form.get('time', '10:00 AM').strip()
    venue = request.form.get('venue', '').strip()
    description = request.form.get('description', '').strip()
    conn = get_db_connection()
    ev = conn.execute(f"SELECT id, club_id FROM events WHERE id = ? AND club_id IN ({all_ph})", [event_id] + assigned_club_ids).fetchone() if assigned_club_ids else None
    if ev and title and date and venue:
        conn.execute("""
            UPDATE events SET title = ?, category = ?, date = ?, time = ?, venue = ?, description = ?
            WHERE id = ?
        """, (title, category, date, time, venue, description, event_id))
        conn.commit()
        flash(f"Event '{title}' updated!", "success")
    conn.close()
    return redirect(url_for('coordinator_events'))


@app.route('/coordinator/events/<int:event_id>/delete', methods=['POST'])
def coordinator_delete_event(event_id):
    admin, assigned_clubs, _, _ = get_current_coordinator()
    if not admin:
        return redirect(url_for('unified_login'))
    assigned_club_ids = [c['id'] for c in assigned_clubs]
    all_ph = ",".join("?" for _ in assigned_club_ids) if assigned_club_ids else "0"
    conn = get_db_connection()
    if assigned_club_ids:
        conn.execute(f"DELETE FROM event_expenses WHERE event_id = ? AND event_id IN (SELECT id FROM events WHERE club_id IN ({all_ph}))", [event_id] + assigned_club_ids)
        conn.execute(f"DELETE FROM events WHERE id = ? AND club_id IN ({all_ph})", [event_id] + assigned_club_ids)
        conn.commit()
    conn.close()
    flash("Event deleted.", "info")
    return redirect(url_for('coordinator_events'))


@app.route('/coordinator/notifications')
def coordinator_notifications():
    admin, assigned_clubs, active_club, unread_notif_count = get_current_coordinator()
    if not admin or not active_club:
        return redirect(url_for('unified_login'))
    club_filter, scoped_ids, filtered_club = parse_club_filter(assigned_clubs)
    club_scope_label = format_club_scope_label(assigned_clubs, filtered_club)
    ph = ",".join("?" for _ in scoped_ids) if scoped_ids else "0"
    conn = get_db_connection()
    if filtered_club:
        notifs = conn.execute("SELECT * FROM notifications WHERE admin_id = ? AND (club_id = ? OR club_id IS NULL) ORDER BY created_at DESC LIMIT 40", (admin['id'], filtered_club['id'])).fetchall()
    else:
        notifs = conn.execute("SELECT * FROM notifications WHERE admin_id = ? ORDER BY created_at DESC LIMIT 40", (admin['id'],)).fetchall()
    sec_instructions = conn.execute(f"""
        SELECT si.*, a.full_name as secretary_name, c.name as club_name
        FROM secretary_instructions si
        JOIN admins a ON si.secretary_id = a.id
        JOIN clubs c ON si.club_id = c.id
        WHERE si.club_id IN ({ph}) ORDER BY si.created_at DESC
    """, scoped_ids).fetchall() if scoped_ids else []
    conn.close()
    return render_template('coordinator_notifications.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=filtered_club or active_club,
                           filtered_club=filtered_club, club_filter=club_filter, club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count,
                           active_page='notifications', notifs=notifs, instructions_list=sec_instructions)


@app.route('/coordinator/notifications/read-all', methods=['POST'])
def coordinator_mark_all_notifs_read():
    admin, _, _, _ = get_current_coordinator()
    if admin:
        conn = get_db_connection()
        conn.execute("UPDATE notifications SET is_read = 1 WHERE admin_id = ?", (admin['id'],))
        conn.commit()
        conn.close()
    return redirect(url_for('coordinator_notifications'))


@app.route('/coordinator/notifications/clear', methods=['POST'])
def coordinator_clear_notifs():
    admin, _, _, _ = get_current_coordinator()
    if admin:
        conn = get_db_connection()
        conn.execute("DELETE FROM notifications WHERE admin_id = ?", (admin['id'],))
        conn.commit()
        conn.close()
        flash("Notifications cleared.", "info")
    return redirect(url_for('coordinator_notifications'))


@app.route('/coordinator/notifications/<int:notif_id>/read', methods=['POST'])
def coordinator_mark_notif_read(notif_id):
    admin, _, _, _ = get_current_coordinator()
    if admin:
        conn = get_db_connection()
        conn.execute("UPDATE notifications SET is_read = 1 WHERE id = ? AND admin_id = ?", (notif_id, admin['id']))
        conn.commit()
        conn.close()
    return redirect(url_for('coordinator_notifications'))


@app.route('/coordinator/instructions/<int:inst_id>/status', methods=['POST'])
def coordinator_update_instruction_status(inst_id):
    admin, assigned_clubs, _, _ = get_current_coordinator()
    if admin:
        assigned_club_ids = [c['id'] for c in assigned_clubs]
        all_ph = ",".join("?" for _ in assigned_club_ids) if assigned_club_ids else "0"
        st = request.form.get('status', 'In Progress')
        note = request.form.get('coordinator_note', '').strip()
        conn = get_db_connection()
        if assigned_club_ids:
            conn.execute(f"UPDATE secretary_instructions SET status = ?, coordinator_note = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND club_id IN ({all_ph})",
                         [st, note, inst_id] + assigned_club_ids)
            conn.commit()
        conn.close()
        flash(f"Instruction status updated to {st}.", "success")
    return redirect(url_for('coordinator_notifications'))


@app.route('/coordinator/profile', methods=['GET', 'POST'])
def coordinator_profile():
    admin, assigned_clubs, active_club, unread_notif_count = get_current_coordinator()
    if not admin or not active_club:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    if request.method == 'POST':
        full_name = request.form.get('full_name', '').strip()
        email = request.form.get('email', '').strip()
        phone = request.form.get('phone', '').strip()
        if full_name and email:
            conn.execute("UPDATE admins SET full_name = ?, email = ?, phone = ? WHERE id = ?", (full_name, email, phone, admin['id']))
            conn.commit()
            session['admin_name'] = full_name
            flash("Coordinator profile updated!", "success")
            admin = conn.execute("SELECT * FROM admins WHERE id = ?", (admin['id'],)).fetchone()
    conn.close()
    return render_template('coordinator_profile.html',
                           admin=admin, assigned_clubs=assigned_clubs, club=active_club,
                           club_scope_label=format_club_scope_label(assigned_clubs),
                           unread_notif_count=unread_notif_count, active_page='profile')


# -------------------------------------------------------------
# 6. STUDENT PORTAL (YEAR-BASED ELIGIBILITY & APPLICATION WORKFLOW)
# -------------------------------------------------------------

@app.route('/student/volunteer-dashboard')
@app.route('/student/dashboard')
def student_dashboard():
    student_id = session.get('student_id')
    if not student_id:
        flash("Please sign in with your student account.", "info")
        return redirect(url_for('unified_login'))

    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    if not student:
        conn.close()
        session.clear()
        return redirect(url_for('unified_login'))

    norm_year = normalize_academic_year(student['year'])
    eligible_pos = get_eligible_position_for_year(norm_year)

    approved_clubs = conn.execute("""
        SELECT c.*,
               COALESCE(
                   (SELECT a.full_name FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club President', 'President') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'President')) LIMIT 1),
                   NULLIF(c.student_coordinator, ''), NULLIF(c.faculty_coordinator, ''), 'Pending Assignment'
               ) as president_name,
               COALESCE(
                   (SELECT a.full_name FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club Secretary', 'Secretary') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'Secretary') OR a.id IN (SELECT sca.secretary_id FROM secretary_club_assignments sca WHERE sca.club_id = c.id)) LIMIT 1),
                   (SELECT a.full_name FROM admins a WHERE a.id = c.secretary_id LIMIT 1),
                   'Pending Assignment'
               ) as secretary_name,
               COALESCE(
                   (SELECT GROUP_CONCAT(a.full_name, ', ') FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club Coordinator', 'Coordinator') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'Coordinator'))),
                   NULLIF(c.faculty_coordinator, ''), 'Pending Assignment'
               ) as coordinator_names
        FROM clubs c
        WHERE COALESCE(c.verification_status, 'Verified Active') IN ('Verified Active', 'Approved', 'Active')
        ORDER BY c.id ASC
    """).fetchall()

    eligible_reqs = conn.execute("""
        SELECT vp.*, c.name as club_name, c.logo_path,
               COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, c.student_coordinator, c.faculty_coordinator, 'Club Coordinator') as creator_name,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id) as applied_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status IN ('Accepted', 'Selected')) as accepted_count
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE vp.status = 'Open'
          AND COALESCE(vp.approval_status, 'Approved') = 'Approved'
          AND COALESCE(c.verification_status, 'Verified Active') IN ('Verified Active', 'Approved', 'Active')
        ORDER BY CASE WHEN COALESCE(vp.position_type, 'Volunteer') = ? THEN 0 ELSE 1 END, vp.created_at DESC LIMIT 8
    """, (eligible_pos,)).fetchall()

    my_apps = conn.execute("""
        SELECT va.*, c.name as club_name, COALESCE(vp.title, va.preferred_position, va.applied_position) as req_title
        FROM volunteer_applications va
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.student_id = ?
        ORDER BY va.applied_at DESC LIMIT 8
    """, (student_id,)).fetchall()

    app_stats = {
        'total': conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE student_id = ?", (student_id,)).fetchone()['cnt'],
        'accepted': conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE student_id = ? AND status IN ('Accepted', 'Selected')", (student_id,)).fetchone()['cnt'],
        'pending': conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE student_id = ? AND status IN ('Pending', 'Submitted', 'Under Review')", (student_id,)).fetchone()['cnt'],
        'rejected': conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE student_id = ? AND status = 'Rejected'", (student_id,)).fetchone()['cnt'],
    }

    notifs = conn.execute("SELECT * FROM notifications WHERE student_id = ? ORDER BY created_at DESC LIMIT 5", (student_id,)).fetchall()
    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    unread_msgs_count = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    applied_pos_ids = {r['position_id'] for r in conn.execute("SELECT position_id FROM volunteer_applications WHERE student_id = ? AND position_id IS NOT NULL AND status != 'Rejected'", (student_id,)).fetchall()}
    conn.close()

    return render_template('student_volunteer_dashboard.html',
                           student=student, norm_year=norm_year, eligible_pos=eligible_pos,
                           approved_clubs=approved_clubs, eligible_reqs=eligible_reqs,
                           applied_pos_ids=applied_pos_ids, my_apps=my_apps, app_stats=app_stats,
                           notifs=notifs, unread_notifs_count=unread_count,
                           unread_msgs_count=unread_msgs_count, active_page='dashboard')


@app.route('/explore-clubs')
@app.route('/volunteer-opportunities')
def explore_clubs_page():
    """Displays all Faculty-approved VIT clubs with search, category filter, real leadership names, and Apply links."""
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    search = request.args.get('search', '').strip()
    cat_filter = request.args.get('category', 'all').strip()
    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    norm_year = normalize_academic_year(student['year'])
    eligible_pos = get_eligible_position_for_year(norm_year)

    categories = [r['category'] for r in conn.execute("SELECT DISTINCT category FROM clubs WHERE COALESCE(verification_status, 'Verified Active') IN ('Verified Active', 'Approved', 'Active') AND category IS NOT NULL ORDER BY category").fetchall()]

    q = """
        SELECT c.*,
               COALESCE(
                   (SELECT a.full_name FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club President', 'President') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'President')) LIMIT 1),
                   NULLIF(c.student_coordinator, ''), NULLIF(c.faculty_coordinator, ''), 'Pending Assignment'
               ) as president_name,
               COALESCE(
                   (SELECT a.full_name FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club Secretary', 'Secretary') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'Secretary') OR a.id IN (SELECT sca.secretary_id FROM secretary_club_assignments sca WHERE sca.club_id = c.id)) LIMIT 1),
                   (SELECT a.full_name FROM admins a WHERE a.id = c.secretary_id LIMIT 1),
                   'Pending Assignment'
               ) as secretary_name,
               COALESCE(
                   (SELECT GROUP_CONCAT(a.full_name, ', ') FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club Coordinator', 'Coordinator') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'Coordinator'))),
                   NULLIF(c.faculty_coordinator, ''), 'Pending Assignment'
               ) as coordinator_names,
               (SELECT COUNT(*) FROM volunteer_positions vp WHERE vp.club_id = c.id AND vp.status = 'Open' AND COALESCE(vp.approval_status, 'Approved') = 'Approved') as open_reqs_count
        FROM clubs c
        WHERE COALESCE(c.verification_status, 'Verified Active') IN ('Verified Active', 'Approved', 'Active')
    """
    params = []
    if search:
        q += " AND (c.name LIKE ? OR c.description LIKE ? OR c.category LIKE ?)"
        w = f"%{search}%"
        params.extend([w, w, w])
    if cat_filter and cat_filter != 'all':
        q += " AND c.category = ?"
        params.append(cat_filter)
    q += " ORDER BY open_reqs_count DESC, c.id ASC"
    clubs = conn.execute(q, params).fetchall()
    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    unread_msgs_count = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()
    return render_template('student_explore_clubs.html',
                           student=student, norm_year=norm_year, eligible_pos=eligible_pos,
                           clubs=clubs, categories=categories, cat_filter=cat_filter, search=search,
                           unread_notifs_count=unread_count, unread_msgs_count=unread_msgs_count, active_page='explore_clubs')


@app.route('/student/requirements')
@app.route('/student/eligible-positions')
def student_eligible_positions():
    """Club Requirements section: active published requirements across clubs with vacancies, creator name & application status."""
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    pos_filter = request.args.get('position', 'All').strip()
    search_q = request.args.get('search', '').strip()
    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    norm_year = normalize_academic_year(student['year'])
    eligible_pos = get_eligible_position_for_year(norm_year)

    q = """
        SELECT vp.*, c.name as club_name, c.category as club_category, c.logo_path,
               COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, c.student_coordinator, c.faculty_coordinator, 'Club Leadership') as creator_name,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id) as applied_count,
               (SELECT COUNT(*) FROM volunteer_applications va WHERE va.position_id = vp.id AND va.status IN ('Accepted', 'Selected')) as accepted_count
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE vp.status = 'Open'
          AND COALESCE(vp.approval_status, 'Approved') = 'Approved'
          AND COALESCE(c.verification_status, 'Verified Active') IN ('Verified Active', 'Approved', 'Active')
    """
    params = []
    if pos_filter and pos_filter != 'All':
        q += " AND COALESCE(vp.position_type, 'Volunteer') = ?"
        params.append(pos_filter)
    if search_q:
        q += " AND (vp.title LIKE ? OR c.name LIKE ? OR COALESCE(vp.skills_required, '') LIKE ?)"
        w = f"%{search_q}%"
        params.extend([w, w, w])
    q += " ORDER BY vp.created_at DESC"
    requirements = conn.execute(q, params).fetchall()

    my_app_rows = conn.execute("SELECT position_id, status FROM volunteer_applications WHERE student_id = ? AND position_id IS NOT NULL", (student_id,)).fetchall()
    applied_pos_status = {r['position_id']: r['status'] for r in my_app_rows}
    applied_pos_ids = set(applied_pos_status.keys())

    app_stats = {
        'total': conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE student_id = ?", (student_id,)).fetchone()['cnt'],
        'accepted': conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE student_id = ? AND status IN ('Accepted', 'Selected')", (student_id,)).fetchone()['cnt'],
        'pending': conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE student_id = ? AND status IN ('Pending', 'Submitted', 'Under Review')", (student_id,)).fetchone()['cnt'],
        'rejected': conn.execute("SELECT COUNT(*) as cnt FROM volunteer_applications WHERE student_id = ? AND status = 'Rejected'", (student_id,)).fetchone()['cnt'],
    }
    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    unread_msgs_count = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()
    return render_template('student_eligible_positions.html',
                           student=student, norm_year=norm_year, eligible_pos=eligible_pos,
                           requirements=requirements, applied_pos_ids=applied_pos_ids,
                           applied_pos_status=applied_pos_status, app_stats=app_stats,
                           pos_filter=pos_filter, search_q=search_q,
                           unread_notifs_count=unread_count, unread_msgs_count=unread_msgs_count,
                           active_page='eligible_positions')


@app.route('/student/clubs/<int:club_id>')
def student_club_detail(club_id):
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    norm_year = normalize_academic_year(student['year'])
    eligible_pos = get_eligible_position_for_year(norm_year)
    club = conn.execute("""
        SELECT c.*,
               COALESCE(
                   (SELECT a.full_name FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club President', 'President') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'President')) LIMIT 1),
                   NULLIF(c.student_coordinator, ''), NULLIF(c.faculty_coordinator, ''), 'Pending Assignment'
               ) as president_name,
               COALESCE(
                   (SELECT a.full_name FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club Secretary', 'Secretary') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'Secretary') OR a.id IN (SELECT sca.secretary_id FROM secretary_club_assignments sca WHERE sca.club_id = c.id)) LIMIT 1),
                   (SELECT a.full_name FROM admins a WHERE a.id = c.secretary_id LIMIT 1),
                   'Pending Assignment'
               ) as secretary_name,
               COALESCE(
                   (SELECT GROUP_CONCAT(a.full_name, ', ') FROM admins a WHERE a.status = 'Active' AND a.role IN ('Club Coordinator', 'Coordinator') AND (a.assigned_club_id = c.id OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id = c.id AND aca.role = 'Coordinator'))),
                   NULLIF(c.faculty_coordinator, ''), 'Pending Assignment'
               ) as coordinator_names
        FROM clubs c WHERE c.id = ?
    """, (club_id,)).fetchone()
    if not club:
        conn.close()
        return redirect(url_for('explore_clubs_page'))
    positions = conn.execute("""
        SELECT vp.*, COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, 'Club Leadership') as creator_name
        FROM volunteer_positions vp
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE vp.club_id = ? AND vp.status = 'Open' AND COALESCE(vp.approval_status, 'Approved') = 'Approved'
        ORDER BY vp.created_at DESC
    """, (club_id,)).fetchall()
    applied_pos_ids = {r['position_id'] for r in conn.execute("SELECT position_id FROM volunteer_applications WHERE student_id = ? AND club_id = ? AND position_id IS NOT NULL AND status != 'Rejected'", (student_id, club_id)).fetchall()}
    applied_roles = {r['applied_position']: r['status'] for r in conn.execute("SELECT applied_position, status FROM volunteer_applications WHERE student_id = ? AND club_id = ? AND status != 'Rejected'", (student_id, club_id)).fetchall()}
    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    unread_msgs_count = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()
    return render_template('student_club_detail.html',
                           club=club, positions=positions, applied_pos_ids=applied_pos_ids, applied_roles=applied_roles,
                           student=student, norm_year=norm_year, eligible_pos=eligible_pos,
                           unread_notifs_count=unread_count, unread_msgs_count=unread_msgs_count, active_page='explore_clubs')


def _route_new_application_notifications(conn, student, club_id, club_name, req_pos_type, app_code, authority_role, approver_id=None, new_app_id=None):
    """Notify Student and ONLY the Exact Assigned Approving Authority (Coordinator/Secretary/President/Faculty Admin)."""
    conn.execute("""
        INSERT INTO notifications (student_id, club_id, title, message, type, link)
        VALUES (?, ?, 'Application Submitted', ?, 'success', '/my-applications')
    """, (student['id'], club_id, f"Your {req_pos_type} application ({app_code}) for {club_name} was received and forwarded to {authority_role}."))

    if req_pos_type in ('Volunteer', 'Club Volunteer'):
        link = f"/coordinator/applications/{new_app_id}" if new_app_id else "/coordinator/applications"
        if approver_id:
            targets = [approver_id]
        else:
            targets = [r['id'] for r in conn.execute("""
                SELECT DISTINCT id FROM admins
                WHERE status = 'Active' AND role IN ('Club Coordinator', 'Coordinator')
                  AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'Coordinator'))
            """, (club_id, club_id)).fetchall()]
        for tid in targets:
            conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'New Volunteer Application', ?, 'info', ?)",
                         (tid, club_id, f"{student['name']} applied for Volunteer ({app_code}) in {club_name}.", link))
    elif req_pos_type == 'Coordinator':
        if approver_id:
            targets = [approver_id]
        else:
            targets = [r['id'] for r in conn.execute("""
                SELECT DISTINCT id FROM admins
                WHERE status = 'Active' AND role IN ('Club Secretary', 'Secretary')
                  AND (assigned_club_id = ?
                       OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'Secretary')
                       OR id IN (SELECT secretary_id FROM secretary_club_assignments WHERE club_id = ?))
            """, (club_id, club_id, club_id)).fetchall()]
        for tid in targets:
            conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'New Coordinator Application', ?, 'info', '/secretary/applications')",
                         (tid, club_id, f"{student['name']} applied for Coordinator ({app_code}) in {club_name}."))
    elif req_pos_type == 'Secretary':
        if approver_id:
            targets = [approver_id]
        else:
            targets = [r['id'] for r in conn.execute("""
                SELECT DISTINCT id FROM admins
                WHERE status = 'Active' AND role IN ('Club President', 'President')
                  AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'President'))
            """, (club_id, club_id)).fetchall()]
        for tid in targets:
            conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'New Secretary Application', ?, 'info', '/president/secretary-applications')",
                         (tid, club_id, f"{student['name']} applied for Secretary ({app_code}) in {club_name}."))
    elif req_pos_type == 'President':
        targets = [r['id'] for r in conn.execute("SELECT id FROM admins WHERE role IN ('Faculty Admin', 'Admin') AND status = 'Active'").fetchall()]
        if approver_id and approver_id not in targets:
            targets.insert(0, approver_id)
        for tid in targets:
            conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, 'New President Application', ?, 'info', '/admin/presidents')",
                         (tid, club_id, f"{student['name']} applied for Club President ({app_code}) of {club_name}."))


def _get_approver_display(conn, club_id, pos_type, position_id=None):
    approver_id, authority_role = resolve_application_approver(conn, club_id, pos_type, position_id)
    if approver_id:
        row = conn.execute("SELECT full_name, username FROM admins WHERE id = ?", (approver_id,)).fetchone()
        if row:
            return authority_role, f"{row['full_name']} (@{row['username']})"
    return authority_role, authority_role


@app.route('/apply-volunteer/<int:position_id>', methods=['GET', 'POST'])
@app.route('/student/apply/<int:position_id>', methods=['GET', 'POST'])
def student_apply_requirement(position_id):
    """Apply directly to a published Club Requirement across Volunteer, Coordinator, Secretary, or President."""
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))

    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    pos = conn.execute("""
        SELECT vp.*, c.name as club_name,
               COALESCE(NULLIF(vp.created_by_name, ''), adm.full_name, c.student_coordinator, 'Club Leadership') as creator_name
        FROM volunteer_positions vp
        JOIN clubs c ON vp.club_id = c.id
        LEFT JOIN admins adm ON adm.id = COALESCE(vp.published_by_admin_id, vp.created_by_secretary_id, vp.coordinator_id)
        WHERE vp.id = ? AND vp.status = 'Open' AND COALESCE(vp.approval_status, 'Approved') = 'Approved'
    """, (position_id,)).fetchone()
    if not pos:
        conn.close()
        flash("Recruitment requirement not found or closed.", "danger")
        return redirect(url_for('student_eligible_positions'))

    norm_year = normalize_academic_year(student['year'])
    eligible_pos = get_eligible_position_for_year(norm_year)
    req_pos_type = pos['position_type'] or 'Volunteer'
    if req_pos_type not in AUTHORITY_BY_POSITION:
        req_pos_type = 'Volunteer'
    authority_role_preview, approver_info = _get_approver_display(conn, pos['club_id'], req_pos_type, position_id)

    if request.method == 'POST':
        dup = conn.execute("SELECT id, status FROM volunteer_applications WHERE student_id = ? AND position_id = ? AND status != 'Rejected'", (student_id, position_id)).fetchone()
        if dup:
            conn.close()
            flash(f"You already have an active application ({dup['status']}) for '{pos['title']}' in {pos['club_name']}.", "warning")
            return redirect(url_for('my_applications_page'))

        why_join = request.form.get('why_join_club', '').strip()
        skills_exp = request.form.get('skills', '').strip()
        additional_info = request.form.get('additional_info', '').strip()
        uploaded_file = request.files.get('resume_file')
        resume_path = student['resume_url']
        if uploaded_file and getattr(uploaded_file, 'filename', '').strip():
            new_rpath, rerr = validate_and_save_resume(uploaded_file, f'app_resume_{student_id}')
            if rerr:
                flash(rerr, "danger")
                conn.close()
                return redirect(url_for('student_apply_requirement', position_id=position_id))
            resume_path = new_rpath
            if not student['resume_url']:
                conn.execute("UPDATE students SET resume_url = ?, resume_filename = ? WHERE id = ?", (new_rpath, os.path.basename(new_rpath), student_id))
        resume_name = os.path.basename(resume_path) if resume_path else (student['resume_filename'] or '')

        if not (why_join and skills_exp):
            flash("Please complete 'Why do you want to join?' and 'Skills and Experience'.", "danger")
            unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
            conn.close()
            return render_template('student_apply_form.html',
                                   student=student, pos=pos, norm_year=norm_year, eligible_pos=eligible_pos,
                                   authority_role=authority_role_preview, approver_info=approver_info,
                                   unread_notifs_count=unread_count, active_page='eligible_positions')

        approver_id, authority_role = resolve_application_approver(conn, pos['club_id'], req_pos_type, position_id)
        assigned_coord_id = approver_id if req_pos_type in ('Volunteer', 'Club Volunteer') else None
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO volunteer_applications (
                student_id, club_id, position_id, coordinator_id, assigned_approver_id, event_id, status, applied_position,
                approving_authority_role, student_year_normalized, preferred_position,
                academic_year, department, prn_number, roll_number, branch, division,
                applicant_photo, resume_filename, resume_path, skills, experience,
                why_join_club, additional_info, viewed_by_coordinator
            ) VALUES (?, ?, ?, ?, ?, ?, 'Pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
        """, (student_id, pos['club_id'], position_id, assigned_coord_id, approver_id, pos['event_id'], req_pos_type, authority_role, norm_year,
              pos['title'], norm_year, student['department'], student['roll_no'], student['class_roll_no'],
              student['branch'] or student['department'], student['division'], student['profile_picture'],
              resume_name, resume_path, skills_exp, skills_exp, why_join, additional_info))
        new_app_id = cur.lastrowid
        app_code = f"APP-2026-{pos['club_id']}-{new_app_id:04d}"
        conn.execute("UPDATE volunteer_applications SET application_code = ? WHERE id = ?", (app_code, new_app_id))
        log_app_history(conn, new_app_id, 'Pending', f"Applied for {req_pos_type} ({pos['title']})", 'Student', student_id)
        _route_new_application_notifications(conn, student, pos['club_id'], pos['club_name'], req_pos_type, app_code, authority_role, approver_id=approver_id, new_app_id=new_app_id)

        conn.commit()
        conn.close()
        flash(f"Application submitted successfully ({app_code}) and forwarded to {authority_role}!", "success")
        return redirect(url_for('my_applications_page'))

    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()
    return render_template('student_apply_form.html',
                           student=student, pos=pos, norm_year=norm_year, eligible_pos=eligible_pos,
                           authority_role=authority_role_preview, approver_info=approver_info,
                           unread_notifs_count=unread_count, active_page='eligible_positions')


@app.route('/student/club-register/<int:club_id>', methods=['GET', 'POST'])
def student_club_register(club_id):
    """Apply directly to any of the 4 club positions (Volunteer, Coordinator, Secretary, President) for any club."""
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    pos_id = request.args.get('position_id', type=int)
    if pos_id:
        return redirect(url_for('student_apply_requirement', position_id=pos_id))

    selected_role = (request.form.get('position') or request.args.get('position') or 'Volunteer').strip()
    if selected_role not in AUTHORITY_BY_POSITION:
        selected_role = 'Volunteer'

    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    club = conn.execute("SELECT * FROM clubs WHERE id = ?", (club_id,)).fetchone()
    if not club:
        conn.close()
        return redirect(url_for('explore_clubs_page'))

    norm_year = normalize_academic_year(student['year'])
    eligible_pos = get_eligible_position_for_year(norm_year)
    authority_role_preview, approver_info = _get_approver_display(conn, club_id, selected_role, None)

    if request.method == 'POST':
        dup = conn.execute("SELECT id, status FROM volunteer_applications WHERE student_id = ? AND club_id = ? AND COALESCE(applied_position, 'Volunteer') = ? AND status != 'Rejected'",
                             (student_id, club_id, selected_role)).fetchone()
        if dup:
            conn.close()
            flash(f"You already have an active {selected_role} application ({dup['status']}) in {club['name']}.", "warning")
            return redirect(url_for('my_applications_page'))

        why_join = request.form.get('why_join_club', '').strip()
        skills_exp = request.form.get('skills', '').strip()
        additional_info = request.form.get('additional_info', '').strip()
        explicit_pos_id = request.form.get('position_id', type=int)
        custom_pref = request.form.get('preferred_position', '').strip()
        uploaded_file = request.files.get('resume_file')
        resume_path = student['resume_url']
        if uploaded_file and getattr(uploaded_file, 'filename', '').strip():
            new_rpath, rerr = validate_and_save_resume(uploaded_file, f'app_resume_{student_id}')
            if rerr:
                flash(rerr, "danger")
                conn.close()
                return redirect(url_for('student_club_register', club_id=club_id, position=selected_role))
            resume_path = new_rpath
            if not student['resume_url']:
                conn.execute("UPDATE students SET resume_url = ?, resume_filename = ? WHERE id = ?", (new_rpath, os.path.basename(new_rpath), student_id))
        resume_name = os.path.basename(resume_path) if resume_path else (student['resume_filename'] or '')

        if not (why_join and skills_exp):
            flash("Please complete both 'Skills & Experience' and 'Statement / Why join'.", "danger")
        else:
            pos_row = conn.execute("SELECT id, title FROM volunteer_positions WHERE id = ? AND club_id = ?", (explicit_pos_id, club_id)).fetchone() if explicit_pos_id else None
            matched_pos_id = pos_row['id'] if pos_row else None
            pref_title = (pos_row['title'] if pos_row else None) or custom_pref or f"Club {selected_role}"
            approver_id, authority_role = resolve_application_approver(conn, club_id, selected_role, matched_pos_id)
            assigned_coord_id = approver_id if selected_role in ('Volunteer', 'Club Volunteer') else None

            cur = conn.cursor()
            cur.execute("""
                INSERT INTO volunteer_applications (
                    student_id, club_id, position_id, coordinator_id, assigned_approver_id, status, applied_position,
                    approving_authority_role, student_year_normalized, preferred_position,
                    academic_year, department, prn_number, roll_number, branch, division,
                    applicant_photo, resume_filename, resume_path, skills, experience,
                    why_join_club, additional_info, viewed_by_coordinator
                ) VALUES (?, ?, ?, ?, ?, 'Pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """, (student_id, club_id, matched_pos_id, assigned_coord_id, approver_id, selected_role, authority_role, norm_year, pref_title,
                  norm_year, student['department'], student['roll_no'], student['class_roll_no'],
                  student['branch'] or student['department'], student['division'], student['profile_picture'],
                  resume_name, resume_path, skills_exp, skills_exp, why_join, additional_info))
            new_app_id = cur.lastrowid
            app_code = f"APP-2026-{club_id}-{new_app_id:04d}"
            conn.execute("UPDATE volunteer_applications SET application_code = ? WHERE id = ?", (app_code, new_app_id))
            log_app_history(conn, new_app_id, 'Pending', f"Applied directly for {selected_role} in {club['name']}", 'Student', student_id)
            _route_new_application_notifications(conn, student, club_id, club['name'], selected_role, app_code, authority_role, approver_id=approver_id, new_app_id=new_app_id)

            conn.commit()
            conn.close()
            flash(f"Application for {selected_role} in {club['name']} submitted ({app_code}) to {authority_role}!", "success")
            return redirect(url_for('my_applications_page'))

    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()
    pseudo_pos = {
        'id': None, 'club_id': club_id, 'club_name': club['name'],
        'title': f"Apply for {selected_role}", 'position_type': selected_role,
        'eligibility': 'Open to all VIT students', 'skills_required': 'Interest & commitment to club activities',
        'responsibilities': f"Serve as {selected_role} for {club['name']}.", 'deadline': 'Open'
    }
    return render_template('student_apply_form.html',
                           student=student, pos=pseudo_pos, club=club, selected_role=selected_role,
                           direct_club_apply=True, norm_year=norm_year, eligible_pos=eligible_pos,
                           authority_role=authority_role_preview, approver_info=approver_info,
                           unread_notifs_count=unread_count, active_page='explore_clubs')


@app.route('/my-applications')
def my_applications_page():
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    norm_year = normalize_academic_year(student['year'])
    eligible_pos = get_eligible_position_for_year(norm_year)
    applications = conn.execute("""
        SELECT va.*, c.name as club_name,
               COALESCE(vp.title, va.preferred_position, va.applied_position) as position_title,
               COALESCE(NULLIF(va.resume_path, ''), s.resume_url) as effective_resume_path,
               ap.full_name as approver_name, ap.username as approver_username
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        LEFT JOIN admins ap ON COALESCE(va.assigned_approver_id, va.coordinator_id) = ap.id
        WHERE va.student_id = ?
        ORDER BY va.applied_at DESC
    """, (student_id,)).fetchall()
    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()
    return render_template('student_my_applications.html',
                           student=student, norm_year=norm_year, eligible_pos=eligible_pos,
                           applications=applications, unread_notifs_count=unread_count, active_page='applications')


@app.route('/student/applications/<int:app_id>')
def student_application_detail(app_id):
    """Student views complete details, interview schedule, Google Meet link, and final result for their own application."""
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    app_rec = conn.execute("""
        SELECT va.*, c.name as club_name, c.category as club_category,
               COALESCE(vp.title, va.preferred_position, va.applied_position) as position_title,
               COALESCE(NULLIF(va.resume_path, ''), s.resume_url) as effective_resume_path
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.id = ?
    """, (app_id,)).fetchone()
    if not app_rec or app_rec['student_id'] != student_id:
        conn.close()
        flash("Unauthorized: You can only view your own applications.", "danger")
        return redirect(url_for('my_applications_page')), 403

    interviews = conn.execute(
        "SELECT * FROM application_interviews WHERE application_id = ? ORDER BY id DESC",
        (app_id,)
    ).fetchall()
    history = conn.execute(
        "SELECT * FROM application_status_history WHERE application_id = ? ORDER BY id DESC",
        (app_id,)
    ).fetchall()
    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()
    return render_template('student_application_detail.html',
                           student=student, norm_year=normalize_academic_year(student['year']),
                           app_rec=app_rec, interviews=interviews, history=history,
                           unread_notifs_count=unread_count, active_page='applications')


@app.route('/student/interviews')
def student_interviews_page():
    """Student Portal -> Interview Schedule: displays all upcoming and past interviews with Join Google Meet button."""
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    interviews = conn.execute("""
        SELECT ai.*, va.application_code, va.applied_position, va.status as app_status,
               va.final_decision, va.final_remarks as app_final_remarks,
               COALESCE(vp.title, va.preferred_position, va.applied_position) as position_title,
               c.name as club_name
        FROM application_interviews ai
        JOIN volunteer_applications va ON ai.application_id = va.id
        JOIN clubs c ON ai.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE ai.student_id = ?
        ORDER BY ai.interview_date DESC, ai.id DESC
    """, (student_id,)).fetchall()
    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()
    return render_template('student_interviews.html',
                           student=student, norm_year=normalize_academic_year(student['year']),
                           interviews=interviews, unread_notifs_count=unread_count, active_page='interviews')


@app.route('/my-profile', methods=['GET', 'POST'])
def my_profile_page():
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        phone = request.form.get('phone', '').strip()
        department = request.form.get('department', '').strip()
        division = request.form.get('division', '').strip()
        skills = request.form.get('skills', '').strip()
        bio = request.form.get('bio', '').strip()
        photo_path = save_uploaded_file(request.files.get('profile_pic'), 'avatars', f'avatar_{student_id}')
        if photo_path:
            conn.execute("UPDATE students SET profile_picture = ? WHERE id = ?", (photo_path, student_id))
        resume_file = request.files.get('resume_file')
        if resume_file and getattr(resume_file, 'filename', '').strip():
            resume_path, err = validate_and_save_resume(resume_file, f'resume_{student_id}')
            if err:
                conn.close()
                flash(err, "danger")
                return redirect(url_for('my_profile_page'))
            conn.execute("UPDATE students SET resume_url = ?, resume_filename = ? WHERE id = ?", (resume_path, os.path.basename(resume_path), student_id))
        conn.execute("""
            UPDATE students SET name = COALESCE(NULLIF(?, ''), name), phone = ?, department = ?, branch = ?, division = ?, skills = ?, bio = ?
            WHERE id = ?
        """, (name, phone, department, department, division, skills, bio, student_id))
        conn.commit()
        if name:
            session['student_name'] = name
        flash("Student profile updated successfully!", "success")
        conn.close()
        return redirect(url_for('my_profile_page'))

    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    norm_year = normalize_academic_year(student['year'])
    eligible_pos = get_eligible_position_for_year(norm_year)
    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    unread_msgs_count = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()
    return render_template('student_my_profile.html',
                           student=student, norm_year=norm_year, eligible_pos=eligible_pos,
                           unread_notifs_count=unread_count, unread_msgs_count=unread_msgs_count, active_page='profile')


@app.route('/student/resume/upload', methods=['POST'])
def student_upload_resume():
    """Dedicated Student Resume Upload / Replace API with strict PDF/DOC/DOCX & size validation."""
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    resume_path, err = validate_and_save_resume(request.files.get('resume_file'), f'resume_{student_id}')
    if err:
        flash(err, "danger")
        return redirect(url_for('my_profile_page'))
    conn = get_db_connection()
    old = conn.execute("SELECT resume_url FROM students WHERE id = ?", (student_id,)).fetchone()
    conn.execute("UPDATE students SET resume_url = ?, resume_filename = ? WHERE id = ?",
                 (resume_path, os.path.basename(resume_path), student_id))
    # Also propagate to active pending applications without explicit custom resume
    conn.execute("UPDATE volunteer_applications SET resume_path = ?, resume_filename = ? WHERE student_id = ? AND (resume_path IS NULL OR resume_path = '')",
                 (resume_path, os.path.basename(resume_path), student_id))
    conn.commit()
    conn.close()
    if old and old['resume_url'] and old['resume_url'].startswith('static/uploads/resumes/'):
        old_abs = resolve_upload_abs_path(old['resume_url'])
        if os.path.exists(old_abs):
            try:
                os.remove(old_abs)
            except OSError:
                pass
    flash(f"Resume uploaded successfully ({os.path.basename(resume_path)})!", "success")
    return redirect(url_for('my_profile_page'))


@app.route('/student/resume/delete', methods=['POST'])
def student_delete_resume():
    """Allow student to delete their uploaded resume cleanly."""
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    row = conn.execute("SELECT resume_url FROM students WHERE id = ?", (student_id,)).fetchone()
    if row and row['resume_url']:
        rel = row['resume_url'].lstrip('/')
        if rel.startswith('static/uploads/resumes/'):
            abs_p = resolve_upload_abs_path(rel)
            if os.path.exists(abs_p):
                try:
                    os.remove(abs_p)
                except OSError:
                    pass
    conn.execute("UPDATE students SET resume_url = NULL, resume_filename = NULL WHERE id = ?", (student_id,))
    conn.commit()
    conn.close()
    flash("Uploaded resume removed.", "info")
    return redirect(url_for('my_profile_page'))


@app.route('/student/resume/download')
def student_download_resume():
    """Preview or download the logged-in student's uploaded resume."""
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    row = conn.execute("SELECT resume_url, resume_filename FROM students WHERE id = ?", (student_id,)).fetchone()
    conn.close()
    if not row or not row['resume_url']:
        flash("No resume uploaded yet.", "warning")
        return redirect(url_for('my_profile_page'))
    abs_p = resolve_upload_abs_path(row['resume_url'])
    if not os.path.exists(abs_p):
        flash("Resume file not found on server.", "danger")
        return redirect(url_for('my_profile_page'))
    as_dl = request.args.get('download') == '1'
    return send_from_directory(os.path.dirname(abs_p), os.path.basename(abs_p), as_attachment=as_dl)


@app.route('/applications/<int:app_id>/resume')
def view_application_resume(app_id):
    """Role-secured resume preview/download for Student owner or authorized Coordinator, Secretary, President, Faculty Admin."""
    student_id = session.get('student_id')
    admin = get_any_current_admin()
    conn = get_db_connection()
    app_rec = conn.execute("SELECT va.*, s.resume_url as student_resume_url FROM volunteer_applications va JOIN students s ON va.student_id = s.id WHERE va.id = ?", (app_id,)).fetchone()
    conn.close()
    if not app_rec:
        flash("Application not found.", "danger")
        return redirect(url_for('unified_login')), 404

    authorized = False
    if student_id and app_rec['student_id'] == student_id:
        authorized = True
    elif admin:
        role = admin['role']
        pos = (app_rec['applied_position'] or 'Volunteer').strip()
        approver_match = (app_rec['assigned_approver_id'] is None or app_rec['assigned_approver_id'] == admin['id'])
        if role in ('Faculty Admin', 'Admin'):
            authorized = True
        else:
            conn_chk = get_db_connection()
            auth_club_ids = set(get_authority_club_ids(conn_chk, admin))
            conn_chk.close()
            if role in ('Club President', 'President') and app_rec['club_id'] in auth_club_ids and pos == 'Secretary' and approver_match:
                authorized = True
            elif role in ('Club Secretary', 'Secretary') and app_rec['club_id'] in auth_club_ids and pos == 'Coordinator' and approver_match:
                authorized = True
            elif role in ('Club Coordinator', 'Coordinator') and app_rec['club_id'] in auth_club_ids and pos in ('Volunteer', 'Club Volunteer', '') and (approver_match or (app_rec['assigned_approver_id'] is None and app_rec['coordinator_id'] in (None, admin['id']))):
                authorized = True

    if not authorized:
        flash("Unauthorized: You do not have permission to view this resume.", "danger")
        return redirect(url_for('unified_login')), 403

    rel = (app_rec['resume_path'] or app_rec['student_resume_url'] or '').lstrip('/')
    if not rel:
        flash("No resume was attached to this application.", "warning")
        return redirect(request.referrer or url_for('unified_login'))
    abs_p = resolve_upload_abs_path(rel)
    if not os.path.exists(abs_p):
        flash("Resume file does not exist on disk.", "danger")
        return redirect(request.referrer or url_for('unified_login'))
    as_dl = request.args.get('download') == '1'
    return send_from_directory(os.path.dirname(abs_p), os.path.basename(abs_p), as_attachment=as_dl)


def validate_meeting_url(url):
    """Validate a real user-pasted meeting URL (Google Meet or valid HTTPS meeting URL). Never fabricates links."""
    raw = (url or '').strip()
    if not raw:
        return False, "Google Meet link is required for Online interviews."
    from urllib.parse import urlparse
    parsed = urlparse(raw)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return False, "Please enter a valid meeting URL starting with https:// (e.g., https://meet.google.com/abc-defg-hij)."
    host = parsed.netloc.lower()
    if 'meet.google.com' in host:
        path_part = (parsed.path or '').strip('/')
        if len(path_part) < 3:
            return False, "Please paste a complete Google Meet link (e.g., https://meet.google.com/abc-defg-hij)."
    return True, raw


def authorize_authority_for_application(conn, app_id):
    """Verify logged-in authority owns this application's club, approval stage, and approver assignment."""
    admin = get_any_current_admin()
    if not admin:
        return None, None, None, ("Please sign in with your authority account.", 401)
    app_rec = conn.execute("""
        SELECT va.*, s.name as student_name, s.roll_no as student_code, s.email as student_email,
               s.phone as student_phone, s.department as student_dept, s.year as student_year,
               s.profile_picture as student_photo,
               COALESCE(NULLIF(va.resume_path, ''), s.resume_url) as effective_resume_path,
               c.name as club_name,
               COALESCE(vp.title, va.preferred_position, va.applied_position) as position_title
        FROM volunteer_applications va
        JOIN students s ON va.student_id = s.id
        JOIN clubs c ON va.club_id = c.id
        LEFT JOIN volunteer_positions vp ON va.position_id = vp.id
        WHERE va.id = ?
    """, (app_id,)).fetchone()
    if not app_rec:
        return admin, None, None, ("Application not found.", 404)

    role = admin['role']
    pos = (app_rec['applied_position'] or 'Volunteer').strip()
    approver_match = (app_rec['assigned_approver_id'] is None or app_rec['assigned_approver_id'] == admin['id'])
    auth_clubs = get_authority_clubs(conn, admin)
    auth_club_ids = {c['id'] for c in auth_clubs}

    allowed = False
    back_endpoint = 'unified_login'
    sidebar_template = 'components/coordinator_sidebar.html'
    if role in ('Club Coordinator', 'Coordinator'):
        allowed = (app_rec['club_id'] in auth_club_ids
                   and pos in ('Volunteer', 'Club Volunteer', '')
                   and (approver_match or (app_rec['assigned_approver_id'] is None and app_rec['coordinator_id'] in (None, admin['id']))))
        back_endpoint = 'coordinator_applications'
        sidebar_template = 'components/coordinator_sidebar.html'
    elif role in ('Club Secretary', 'Secretary'):
        allowed = (app_rec['club_id'] in auth_club_ids and pos == 'Coordinator' and approver_match)
        back_endpoint = 'secretary_applications'
        sidebar_template = 'components/secretary_sidebar.html'
    elif role in ('Club President', 'President'):
        allowed = (app_rec['club_id'] in auth_club_ids and pos == 'Secretary' and approver_match)
        back_endpoint = 'president_secretary_applications'
        sidebar_template = 'components/president_sidebar.html'
    elif role in ('Faculty Admin', 'Admin'):
        allowed = (pos == 'President')
        back_endpoint = 'admin_presidents'
        sidebar_template = 'components/faculty_sidebar.html'

    if not allowed:
        return admin, app_rec, {'back_endpoint': back_endpoint, 'sidebar_template': sidebar_template}, ("Unauthorized: You cannot access applications outside your club or approval stage.", 403)

    student_row = conn.execute("SELECT * FROM students WHERE id = ?", (app_rec['student_id'],)).fetchone()
    if is_self_application(admin, student_row):
        return admin, app_rec, {'back_endpoint': back_endpoint, 'sidebar_template': sidebar_template}, ("Security Rule: You cannot manage your own application.", 403)

    club = conn.execute("SELECT * FROM clubs WHERE id = ?", (app_rec['club_id'],)).fetchone()
    unread_n = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    unread_m = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    ctx = {
        'club': club,
        'assigned_clubs': auth_clubs,
        'club_scope_label': format_club_scope_label(auth_clubs, club),
        'unread_notif_count': unread_n + unread_m,
        'back_endpoint': back_endpoint,
        'sidebar_template': sidebar_template,
    }
    return admin, app_rec, ctx, None


@app.route('/applications/<int:app_id>/detail')
def authority_application_detail(app_id):
    """Unified authorized Application Detail view for Secretary, President, Faculty Admin, and Coordinator."""
    conn = get_db_connection()
    admin, app_rec, ctx, err = authorize_authority_for_application(conn, app_id)
    if err:
        msg, code = err
        conn.close()
        flash(msg, "danger")
        if code == 401:
            return redirect(url_for('unified_login')), 401
        return redirect(url_for(ctx['back_endpoint']) if ctx else url_for('unified_login')), code

    interviews = conn.execute("SELECT * FROM application_interviews WHERE application_id = ? ORDER BY id DESC", (app_id,)).fetchall()
    history = conn.execute("SELECT * FROM application_status_history WHERE application_id = ? ORDER BY id DESC", (app_id,)).fetchall()
    conn.close()
    return render_template('authority_application_detail.html',
                           admin=admin, club=ctx['club'], assigned_clubs=ctx.get('assigned_clubs'),
                           club_scope_label=ctx.get('club_scope_label'), unread_notif_count=ctx['unread_notif_count'],
                           sidebar_template=ctx['sidebar_template'], back_endpoint=ctx['back_endpoint'],
                           app_rec=app_rec, interviews=interviews, history=history, active_page='applications')


@app.route('/applications/<int:app_id>/schedule-interview', methods=['GET', 'POST'])
def authority_schedule_interview(app_id):
    """Schedule, Reschedule, or Cancel Interview for shortlisted applications across all authority roles."""
    conn = get_db_connection()
    admin, app_rec, ctx, err = authorize_authority_for_application(conn, app_id)
    if err:
        msg, code = err
        conn.close()
        flash(msg, "danger")
        if code == 401:
            return redirect(url_for('unified_login')), 401
        return redirect(url_for(ctx['back_endpoint']) if ctx else url_for('unified_login')), code

    if request.method == 'POST':
        action_type = request.form.get('action_type', 'schedule').strip().lower()
        if action_type == 'cancel':
            conn.execute("""
                UPDATE application_interviews SET status = 'Cancelled', updated_at = CURRENT_TIMESTAMP
                WHERE application_id = ? AND status IN ('Scheduled', 'Rescheduled')
            """, (app_id,))
            conn.execute("""
                UPDATE volunteer_applications
                SET status = 'Accepted', interview_status = 'Cancelled',
                    interview_remarks = COALESCE(NULLIF(?, ''), interview_remarks)
                WHERE id = ?
            """, (request.form.get('remarks', '').strip(), app_id))
            log_app_history(conn, app_id, 'Interview Cancelled', request.form.get('remarks', '').strip() or 'Interview cancelled by authority', admin['role'], admin['id'])
            conn.execute("""
                INSERT INTO notifications (student_id, club_id, title, message, type, link)
                VALUES (?, ?, 'Interview Cancelled', ?, 'warning', '/student/interviews')
            """, (app_rec['student_id'], app_rec['club_id'],
                  f"Your interview for {app_rec['position_title']} in {app_rec['club_name']} ({app_rec['application_code'] or app_id}) has been cancelled. Check My Applications for updates."))
            conn.commit()
            conn.close()
            flash("Interview cancelled and student notified.", "info")
            return redirect(url_for(ctx['back_endpoint']))

        if app_rec['status'] not in ('Accepted', 'Shortlisted', 'Interview Scheduled'):
            conn.close()
            flash("Please Accept / Shortlist the application before scheduling an interview.", "warning")
            return redirect(url_for(ctx['back_endpoint'])), 400

        interview_date = request.form.get('interview_date', '').strip()
        start_time = request.form.get('start_time', '').strip()
        end_time = request.form.get('end_time', '').strip()
        interview_mode = request.form.get('interview_mode', 'Online – Google Meet').strip()
        meeting_link = request.form.get('meeting_link', '').strip()
        venue = request.form.get('venue', '').strip()
        instructions = request.form.get('instructions', '').strip()
        interviewer_name = request.form.get('interviewer_name', '').strip() or admin['full_name']
        remarks = request.form.get('remarks', '').strip()

        if not (interview_date and start_time and end_time):
            conn.close()
            flash("Interview Date, Start Time, and End Time are required.", "danger")
            return redirect(url_for('authority_schedule_interview', app_id=app_id))

        is_online = interview_mode.lower().startswith('online')
        if is_online:
            ok, link_or_err = validate_meeting_url(meeting_link)
            if not ok:
                conn.close()
                flash(link_or_err, "danger")
                return redirect(url_for('authority_schedule_interview', app_id=app_id))
            meeting_link = link_or_err
            venue = venue or 'Online – Google Meet'
        else:
            if not venue:
                conn.close()
                flash("Please enter Campus Venue / Room Number for Offline interview.", "danger")
                return redirect(url_for('authority_schedule_interview', app_id=app_id))
            meeting_link = ''

        is_reschedule = (app_rec['status'] == 'Interview Scheduled' or action_type == 'reschedule' or bool(app_rec['interview_date']))
        iv_status = 'Rescheduled' if is_reschedule else 'Scheduled'

        if is_reschedule:
            conn.execute("""
                UPDATE application_interviews SET status = 'Superseded', updated_at = CURRENT_TIMESTAMP
                WHERE application_id = ? AND status IN ('Scheduled', 'Rescheduled')
            """, (app_id,))

        conn.execute("""
            INSERT INTO application_interviews (
                application_id, student_id, club_id, interviewer_id, interviewer_name,
                interview_date, start_time, end_time, interview_mode, meeting_link,
                venue, instructions, remarks, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (app_id, app_rec['student_id'], app_rec['club_id'], admin['id'], interviewer_name,
              interview_date, start_time, end_time, interview_mode, meeting_link,
              venue, instructions, remarks, iv_status))

        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Interview Scheduled',
                interview_status = ?,
                interview_date = ?,
                interview_start_time = ?,
                interview_end_time = ?,
                interview_mode = ?,
                meeting_link = ?,
                interview_venue = ?,
                interview_instructions = ?,
                interviewer_id = ?,
                interviewer_name = ?,
                interview_remarks = ?,
                interview_scheduled_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (iv_status, interview_date, start_time, end_time, interview_mode, meeting_link,
              venue, instructions, admin['id'], interviewer_name, remarks, app_id))

        log_app_history(conn, app_id, 'Interview Scheduled',
                        f"{iv_status} on {interview_date} ({start_time} - {end_time}) [{interview_mode}] by {interviewer_name}",
                        admin['role'], admin['id'])

        if is_reschedule:
            notif_title = "Interview Rescheduled"
            notif_msg = (f"Your interview schedule for {app_rec['position_title']} in {app_rec['club_name']} ({app_rec['application_code'] or app_id}) "
                         f"has been updated. New schedule: {interview_date} from {start_time} to {end_time} ({interview_mode}).")
        else:
            notif_title = "Interview Scheduled"
            notif_msg = (f"Congratulations! Your application ({app_rec['application_code'] or app_id}) has been shortlisted. "
                         f"Your interview for {app_rec['position_title']} in {app_rec['club_name']} is scheduled on {interview_date} at {start_time} - {end_time} ({interview_mode}).")

        conn.execute("""
            INSERT INTO notifications (student_id, club_id, title, message, type, link)
            VALUES (?, ?, ?, ?, 'info', '/student/interviews')
        """, (app_rec['student_id'], app_rec['club_id'], notif_title, notif_msg))

        conn.commit()
        conn.close()
        flash(f"Interview {iv_status.lower()} successfully for {app_rec['student_name']} on {interview_date} at {start_time}!", "success")
        return redirect(url_for(ctx['back_endpoint']))

    latest_iv = conn.execute("SELECT * FROM application_interviews WHERE application_id = ? ORDER BY id DESC LIMIT 1", (app_id,)).fetchone()
    conn.close()
    return render_template('schedule_interview.html',
                           admin=admin, club=ctx['club'], assigned_clubs=ctx.get('assigned_clubs'),
                           club_scope_label=ctx.get('club_scope_label'), unread_notif_count=ctx['unread_notif_count'],
                           sidebar_template=ctx['sidebar_template'], back_endpoint=ctx['back_endpoint'],
                           app_rec=app_rec, latest_iv=latest_iv, active_page='applications')


@app.route('/applications/<int:app_id>/final-selection', methods=['POST'])
def authority_final_selection(app_id):
    """Record final interview result (Selected or Not Selected) with authority, timestamp, remarks & role promotion."""
    conn = get_db_connection()
    admin, app_rec, ctx, err = authorize_authority_for_application(conn, app_id)
    if err:
        msg, code = err
        conn.close()
        flash(msg, "danger")
        if code == 401:
            return redirect(url_for('unified_login')), 401
        return redirect(url_for(ctx['back_endpoint']) if ctx else url_for('unified_login')), code

    result = request.form.get('result', '').strip()
    final_remarks = request.form.get('final_remarks', '').strip()
    if result not in ('Selected', 'Not Selected'):
        conn.close()
        flash("Invalid final selection result.", "danger")
        return redirect(url_for(ctx['back_endpoint'])), 400

    pos_type = (app_rec['applied_position'] or 'Volunteer').strip()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (app_rec['student_id'],)).fetchone()

    if result == 'Selected':
        remarks_val = final_remarks or f"Selected as {pos_type} in {app_rec['club_name']}"
        promo_msg = ""
        if pos_type in ('Coordinator', 'Secretary', 'President'):
            target_role = f"Club {pos_type}"
            if pos_type == 'President':
                prev_pres = conn.execute("""
                    SELECT id, assigned_club_id FROM admins
                    WHERE status = 'Active' AND role IN ('Club President', 'President')
                      AND (assigned_club_id = ? OR id IN (SELECT admin_id FROM authority_club_assignments WHERE club_id = ? AND role = 'President'))
                """, (app_rec['club_id'], app_rec['club_id'])).fetchall()
                for pp in prev_pres:
                    conn.execute("DELETE FROM authority_club_assignments WHERE admin_id = ? AND club_id = ? AND role = 'President'", (pp['id'], app_rec['club_id']))
                    rem = conn.execute("SELECT club_id FROM authority_club_assignments WHERE admin_id = ? ORDER BY is_primary DESC, club_id ASC", (pp['id'],)).fetchall()
                    if rem:
                        if pp['assigned_club_id'] == app_rec['club_id']:
                            conn.execute("UPDATE admins SET assigned_club_id = ? WHERE id = ?", (rem[0]['club_id'], pp['id']))
                    else:
                        conn.execute("UPDATE admins SET status = 'Inactive' WHERE id = ?", (pp['id'],))
            _, uname = promote_student_to_role(conn, student, app_rec['club_id'], target_role, admin)
            promo_msg = f" Your {target_role} portal login is now active (username: '{uname}' or '{student['email']}')."

        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Selected',
                final_decision = 'Selected',
                interview_status = 'Completed',
                final_selection_authority_id = ?,
                final_selection_authority = ?,
                selection_date = CURRENT_TIMESTAMP,
                final_remarks = ?,
                coordinator_remarks = ?,
                evaluated_by = ?,
                evaluated_by_id = ?,
                decision_timestamp = CURRENT_TIMESTAMP,
                result_published_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (admin['id'], admin['full_name'], remarks_val, remarks_val, admin['full_name'], admin['id'], app_id))

        conn.execute("""
            UPDATE application_interviews
            SET status = 'Completed', selection_result = 'Selected', final_remarks = ?, updated_at = CURRENT_TIMESTAMP
            WHERE application_id = ? AND status IN ('Scheduled', 'Rescheduled', 'Completed')
        """, (remarks_val, app_id))

        if app_rec['position_id']:
            pos_row = conn.execute("SELECT members_required, vacancies FROM volunteer_positions WHERE id = ?", (app_rec['position_id'],)).fetchone()
            if pos_row:
                tot = pos_row['members_required'] or pos_row['vacancies'] or 5
                acc = conn.execute("SELECT COUNT(*) as c FROM volunteer_applications WHERE position_id = ? AND status IN ('Accepted', 'Selected')", (app_rec['position_id'],)).fetchone()['c']
                conn.execute("UPDATE volunteer_positions SET vacancies = ? WHERE id = ?", (max(0, tot - acc), app_rec['position_id']))

        log_app_history(conn, app_id, 'Selected', remarks_val, admin['role'], admin['id'])
        conn.execute("""
            INSERT INTO notifications (student_id, club_id, title, message, type, link)
            VALUES (?, ?, 'Congratulations! Final Selection Announced', ?, 'success', '/my-applications')
        """, (student['id'], app_rec['club_id'],
              f"Congratulations! You have been selected for {app_rec['position_title']} ({pos_type}) in {app_rec['club_name']}.{promo_msg} Remarks: {remarks_val}"))
        flash(f"Marked {student['name']} as SELECTED for {app_rec['position_title']}!", "success")
    else:
        remarks_val = final_remarks or "Not selected after interview evaluation."
        conn.execute("""
            UPDATE volunteer_applications
            SET status = 'Not Selected',
                final_decision = 'Not Selected',
                interview_status = 'Completed',
                final_selection_authority_id = ?,
                final_selection_authority = ?,
                selection_date = CURRENT_TIMESTAMP,
                final_remarks = ?,
                coordinator_remarks = ?,
                evaluated_by = ?,
                evaluated_by_id = ?,
                decision_timestamp = CURRENT_TIMESTAMP,
                result_published_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (admin['id'], admin['full_name'], remarks_val, remarks_val, admin['full_name'], admin['id'], app_id))

        conn.execute("""
            UPDATE application_interviews
            SET status = 'Completed', selection_result = 'Not Selected', final_remarks = ?, updated_at = CURRENT_TIMESTAMP
            WHERE application_id = ? AND status IN ('Scheduled', 'Rescheduled', 'Completed')
        """, (remarks_val, app_id))

        log_app_history(conn, app_id, 'Not Selected', remarks_val, admin['role'], admin['id'])
        conn.execute("""
            INSERT INTO notifications (student_id, club_id, title, message, type, link)
            VALUES (?, ?, 'Interview Result: Not Selected', ?, 'warning', '/my-applications')
        """, (student['id'], app_rec['club_id'],
              f"Your interview result for {app_rec['position_title']} in {app_rec['club_name']} is Not Selected. Remarks: {remarks_val}"))
        flash(f"Marked {student['name']} as Not Selected.", "info")

    conn.commit()
    conn.close()
    return redirect(url_for(ctx['back_endpoint']))


@app.route('/student/notifications')
def student_notifications_page():
    student_id = session.get('student_id')
    if not student_id:
        return redirect(url_for('unified_login'))
    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    notifs = conn.execute("SELECT * FROM notifications WHERE student_id = ? ORDER BY created_at DESC LIMIT 50", (student_id,)).fetchall()
    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()
    return render_template('student_notifications.html',
                           student=student, notifs=notifs, unread_notifs_count=unread_count, active_page='notifications')


@app.route('/student/notifications/read-all', methods=['POST'])
def student_mark_all_notifs_read():
    student_id = session.get('student_id')
    if student_id:
        conn = get_db_connection()
        conn.execute("UPDATE notifications SET is_read = 1 WHERE student_id = ?", (student_id,))
        conn.commit()
        conn.close()
    return redirect(url_for('student_notifications_page'))


@app.route('/student/notifications/<int:notif_id>/read', methods=['POST'])
def student_mark_notif_read(notif_id):
    student_id = session.get('student_id')
    if student_id:
        conn = get_db_connection()
        conn.execute("UPDATE notifications SET is_read = 1 WHERE id = ? AND student_id = ?", (notif_id, student_id))
        conn.commit()
        conn.close()
    return redirect(url_for('student_notifications_page'))


# -------------------------------------------------------------
# 7. INTERNAL ROLE-RESTRICTED MESSAGING & REPORTS SYSTEM
# -------------------------------------------------------------

@app.route('/messages', methods=['GET', 'POST'])
def internal_messages():
    """Unified Multi-Role Messaging for Admin/Leadership (Faculty Admin, President, Secretary, Coordinator) + Student Replies."""
    admin = get_any_current_admin()
    if not admin:
        if session.get('student_id'):
            return redirect(url_for('student_messages'))
        flash("Please sign in with an administrative / leadership role to access messaging.", "info")
        return redirect(url_for('unified_login'))

    sender_role = admin['role']
    allowed_roles = MESSAGE_PERMISSIONS.get(sender_role, [])
    conn = get_db_connection()
    authority_clubs = get_authority_clubs(conn, admin)
    authority_club_ids = [c['id'] for c in authority_clubs]
    club_scope_label = format_club_scope_label(authority_clubs)

    if request.method == 'POST':
        target_key = request.form.get('recipient_key', '').strip()
        receiver_admin_id = request.form.get('receiver_admin_id', type=int)
        receiver_student_id = request.form.get('receiver_student_id', type=int)
        parent_msg_id = request.form.get('parent_message_id', type=int)
        msg_club_id = request.form.get('club_id', type=int) or (authority_club_ids[0] if authority_club_ids else admin['assigned_club_id'])
        if authority_club_ids and msg_club_id not in authority_club_ids:
            msg_club_id = authority_club_ids[0]
        subject = request.form.get('subject', '').strip()
        content = request.form.get('content', '').strip()

        if target_key.startswith('admin:'):
            receiver_admin_id = int(target_key.split(':', 1)[1])
        elif target_key.startswith('student:'):
            receiver_student_id = int(target_key.split(':', 1)[1])

        if receiver_student_id:
            if not can_send_message(sender_role, 'Student'):
                conn.close()
                flash(f"Permission Denied: Role '{sender_role}' is not permitted to message Students.", "danger")
                return redirect(url_for('internal_messages')), 403
            st_rec = conn.execute("SELECT * FROM students WHERE id = ?", (receiver_student_id,)).fetchone()
            if not st_rec:
                conn.close()
                flash("Recipient student not found.", "danger")
                return redirect(url_for('internal_messages')), 404
            if not (subject and content):
                flash("Subject and message content are required.", "danger")
            else:
                conn.execute("""
                    INSERT INTO messages (
                        sender_admin_id, sender_role, sender_name,
                        receiver_student_id, receiver_role, receiver_name,
                        club_id, subject, content, parent_message_id
                    ) VALUES (?, ?, ?, ?, 'Student', ?, ?, ?, ?, ?)
                """, (admin['id'], sender_role, admin['full_name'], st_rec['id'], st_rec['name'],
                      msg_club_id, subject, content, parent_msg_id))
                conn.execute("""
                    INSERT INTO notifications (student_id, club_id, title, message, type, link)
                    VALUES (?, ?, ?, ?, 'info', '/student/messages')
                """, (st_rec['id'], msg_club_id, f"New Message from {admin['full_name']} ({sender_role})", subject))
                conn.commit()
                flash(f"Message sent to {st_rec['name']} (Student)!", "success")
            conn.close()
            return redirect(url_for('internal_messages'))

        receiver = conn.execute("SELECT * FROM admins WHERE id = ? AND status = 'Active'", (receiver_admin_id,)).fetchone() if receiver_admin_id else None
        if not receiver or not can_send_message(sender_role, receiver['role']):
            conn.close()
            flash(f"Permission Denied: Role '{sender_role}' is not permitted to message '{receiver['role'] if receiver else 'Unknown'}'.", "danger")
            return redirect(url_for('internal_messages')), 403

        if not (subject and content):
            flash("Subject and message content are required.", "danger")
        else:
            final_club_id = msg_club_id or receiver['assigned_club_id']
            conn.execute("""
                INSERT INTO messages (
                    sender_admin_id, sender_role, sender_name,
                    receiver_admin_id, receiver_role, receiver_name,
                    club_id, subject, content, parent_message_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (admin['id'], sender_role, admin['full_name'], receiver['id'], receiver['role'], receiver['full_name'],
                  final_club_id, subject, content, parent_msg_id))
            conn.execute("""
                INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                VALUES (?, ?, ?, ?, 'info', '/messages')
            """, (receiver['id'], final_club_id or receiver['assigned_club_id'], f"New Message from {admin['full_name']} ({sender_role})", subject))
            conn.commit()
            flash(f"Message sent to {receiver['full_name']} ({receiver['role']})!", "success")
        conn.close()
        return redirect(url_for('internal_messages'))

    # Admin recipients honoring permissions and multi-club assignments
    admin_allowed = [r for r in allowed_roles if r != 'Student']
    ph = ",".join("?" for _ in admin_allowed) if admin_allowed else "''"
    recipients_q = f"""
        SELECT DISTINCT a.id, a.full_name, a.role,
               COALESCE(
                   NULLIF((SELECT GROUP_CONCAT(c2.name, ' & ')
                           FROM clubs c2
                           WHERE c2.id = a.assigned_club_id
                              OR c2.id IN (SELECT aca2.club_id FROM authority_club_assignments aca2 WHERE aca2.admin_id = a.id)), ''),
                   'College Administration'
               ) as club_name
        FROM admins a
        WHERE a.status = 'Active' AND a.id != ? AND a.role IN ({ph})
    """
    params = [admin['id']] + list(admin_allowed)
    if sender_role in ('Club Secretary', 'Secretary', 'Club Coordinator', 'Coordinator', 'Club President', 'President') and authority_club_ids:
        cid_ph = ",".join("?" for _ in authority_club_ids)
        recipients_q += f"""
            AND (a.role = 'Faculty Admin'
                 OR a.assigned_club_id IN ({cid_ph})
                 OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id IN ({cid_ph})))
        """
        params.extend(authority_club_ids)
        params.extend(authority_club_ids)
    recipients = conn.execute(recipients_q + " ORDER BY a.role, a.full_name", params).fetchall() if admin_allowed else []

    student_recipients = []
    if 'Student' in allowed_roles:
        if authority_club_ids:
            cid_ph = ",".join("?" for _ in authority_club_ids)
            student_recipients = conn.execute(f"""
                SELECT DISTINCT s.id, s.name as full_name, s.roll_no, s.year
                FROM students s
                LEFT JOIN volunteer_applications va ON va.student_id = s.id AND va.club_id IN ({cid_ph})
                ORDER BY CASE WHEN va.id IS NOT NULL THEN 0 ELSE 1 END, s.name ASC LIMIT 80
            """, authority_club_ids).fetchall()
        else:
            student_recipients = conn.execute("SELECT id, name as full_name, roll_no, year FROM students ORDER BY name ASC LIMIT 80").fetchall()

    inbox = conn.execute("""
        SELECT m.*,
               COALESCE(m.sender_name, sa.full_name, ss.name, 'User') as sender_name,
               COALESCE(c.name, '') as club_name
        FROM messages m
        LEFT JOIN admins sa ON m.sender_admin_id = sa.id
        LEFT JOIN students ss ON m.sender_student_id = ss.id
        LEFT JOIN clubs c ON m.club_id = c.id
        WHERE m.receiver_admin_id = ?
        ORDER BY m.created_at DESC
    """, (admin['id'],)).fetchall()
    sent = conn.execute("""
        SELECT m.*,
               COALESCE(m.receiver_name, ra.full_name, rs.name, 'User') as receiver_name,
               COALESCE(c.name, '') as club_name
        FROM messages m
        LEFT JOIN admins ra ON m.receiver_admin_id = ra.id
        LEFT JOIN students rs ON m.receiver_student_id = rs.id
        LEFT JOIN clubs c ON m.club_id = c.id
        WHERE m.sender_admin_id = ?
        ORDER BY m.created_at DESC
    """, (admin['id'],)).fetchall()
    unread_notif_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    unread_msg_count = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    club = authority_clubs[0] if authority_clubs else (conn.execute("SELECT * FROM clubs WHERE id = ?", (admin['assigned_club_id'],)).fetchone() if admin['assigned_club_id'] else None)
    preselect_student_id = request.args.get('to_student', type=int)
    conn.close()

    return render_template('internal_messages.html',
                           admin=admin, club=club, assigned_clubs=authority_clubs,
                           club_scope_label=club_scope_label,
                           unread_notif_count=unread_notif_count + unread_msg_count,
                           unread_msg_count=unread_msg_count, active_page='messages',
                           recipients=recipients, student_recipients=student_recipients,
                           preselect_student_id=preselect_student_id,
                           inbox=inbox, sent=sent)


@app.route('/messages/<int:msg_id>/read', methods=['POST'])
def mark_message_read(msg_id):
    admin = get_any_current_admin()
    if admin:
        conn = get_db_connection()
        conn.execute("UPDATE messages SET is_read = 1 WHERE id = ? AND receiver_admin_id = ?", (msg_id, admin['id']))
        conn.commit()
        conn.close()
    return redirect(url_for('internal_messages'))


@app.route('/student/messages', methods=['GET', 'POST'])
def student_messages():
    """Student Messaging Inbox, Sent, New Message & Replies to Coordinators, Secretaries, and Presidents."""
    student_id = session.get('student_id')
    if not student_id:
        flash("Please sign in with your student account.", "info")
        return redirect(url_for('unified_login'))

    conn = get_db_connection()
    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    norm_year = normalize_academic_year(student['year'])
    eligible_pos = get_eligible_position_for_year(norm_year)

    if request.method == 'POST':
        receiver_id = request.form.get('receiver_admin_id', type=int)
        parent_msg_id = request.form.get('parent_message_id', type=int)
        related_app_id = request.form.get('related_app_id', type=int)
        subject = request.form.get('subject', '').strip()
        content = request.form.get('content', '').strip()

        receiver = conn.execute("SELECT * FROM admins WHERE id = ? AND status = 'Active'", (receiver_id,)).fetchone() if receiver_id else None
        if not receiver or receiver['role'] not in ('Club Coordinator', 'Coordinator', 'Club Secretary', 'Secretary', 'Club President', 'President'):
            conn.close()
            flash("Permission Denied: Students can message Club Coordinators, Secretaries, and Presidents.", "danger")
            return redirect(url_for('student_messages')), 403

        if not (subject and content):
            flash("Subject and message content are required.", "danger")
        else:
            conn.execute("""
                INSERT INTO messages (
                    sender_student_id, sender_role, sender_name,
                    receiver_admin_id, receiver_role, receiver_name,
                    club_id, subject, content, parent_message_id, related_app_id
                ) VALUES (?, 'Student', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (student_id, student['name'], receiver['id'], receiver['role'], receiver['full_name'],
                  receiver['assigned_club_id'], subject, content, parent_msg_id, related_app_id))
            conn.execute("""
                INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                VALUES (?, ?, ?, ?, 'info', '/messages')
            """, (receiver['id'], receiver['assigned_club_id'], f"Student Query from {student['name']}", subject))
            conn.commit()
            flash(f"Message sent to {receiver['full_name']} ({receiver['role']})!", "success")
        conn.close()
        return redirect(url_for('student_messages'))

    recipients = conn.execute("""
        SELECT a.id, a.full_name, a.role,
               COALESCE(
                   NULLIF((SELECT GROUP_CONCAT(c2.name, ' & ')
                           FROM clubs c2
                           WHERE c2.id = a.assigned_club_id
                              OR c2.id IN (SELECT aca2.club_id FROM authority_club_assignments aca2 WHERE aca2.admin_id = a.id)), ''),
                   'VIT Club'
               ) as club_name
        FROM admins a
        WHERE a.status = 'Active' AND a.role IN ('Club Coordinator', 'Coordinator', 'Club Secretary', 'Secretary', 'Club President', 'President')
        ORDER BY club_name ASC, a.role ASC, a.full_name ASC
    """).fetchall()

    inbox = conn.execute("""
        SELECT m.*, COALESCE(m.sender_name, sa.full_name, 'Leadership') as sender_name, COALESCE(c.name, '') as club_name
        FROM messages m
        LEFT JOIN admins sa ON m.sender_admin_id = sa.id
        LEFT JOIN clubs c ON m.club_id = c.id
        WHERE m.receiver_student_id = ?
        ORDER BY m.created_at DESC
    """, (student_id,)).fetchall()
    sent = conn.execute("""
        SELECT m.*, COALESCE(m.receiver_name, ra.full_name, 'Leadership') as receiver_name, COALESCE(c.name, '') as club_name
        FROM messages m
        LEFT JOIN admins ra ON m.receiver_admin_id = ra.id
        LEFT JOIN clubs c ON m.club_id = c.id
        WHERE m.sender_student_id = ?
        ORDER BY m.created_at DESC
    """, (student_id,)).fetchall()
    unread_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    unread_msgs_count = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE receiver_student_id = ? AND is_read = 0", (student_id,)).fetchone()['cnt']
    conn.close()

    return render_template('student_messages.html',
                           student=student, norm_year=norm_year, eligible_pos=eligible_pos,
                           recipients=recipients, inbox=inbox, sent=sent,
                           unread_notifs_count=unread_count, unread_msgs_count=unread_msgs_count,
                           active_page='messages')


@app.route('/student/messages/<int:msg_id>/read', methods=['POST'])
def student_mark_message_read(msg_id):
    student_id = session.get('student_id')
    if student_id:
        conn = get_db_connection()
        conn.execute("UPDATE messages SET is_read = 1 WHERE id = ? AND receiver_student_id = ?", (msg_id, student_id))
        conn.commit()
        conn.close()
    return redirect(url_for('student_messages'))


@app.route('/reports', methods=['GET', 'POST'])
def submit_report_issue():
    """President, Secretary, and Coordinator submit club problems / complaints to higher authority / Faculty Admin."""
    admin = get_any_current_admin()
    if not admin or admin['role'] not in ('Club President', 'President', 'Club Secretary', 'Secretary', 'Club Coordinator', 'Coordinator'):
        flash("Access Denied.", "danger")
        return redirect(url_for('unified_login'))

    conn = get_db_connection()
    if request.method == 'POST':
        issue_category = request.form.get('issue_category', 'Club Operations').strip()
        subject = request.form.get('subject', '').strip()
        description = request.form.get('description', '').strip()
        att_path = save_uploaded_file(request.files.get('attachment'), 'report_attachments', f'rep_{admin["id"]}')
        if subject and description:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO reports_issues (
                    reported_by_admin_id, reported_by_role, club_id, target_authority_role,
                    issue_category, subject, description, attachment_path, status
                ) VALUES (?, ?, ?, 'Faculty Admin', ?, ?, ?, ?, 'Pending')
            """, (admin['id'], admin['role'], admin['assigned_club_id'], issue_category, subject, description, att_path))
            rep_id = cur.lastrowid
            rep_code = f"REP-2026-{rep_id:04d}"
            conn.execute("UPDATE reports_issues SET report_code = ? WHERE id = ?", (rep_code, rep_id))
            for fa in conn.execute("SELECT id FROM admins WHERE role = 'Faculty Admin' AND status = 'Active'").fetchall():
                conn.execute("INSERT INTO notifications (admin_id, club_id, title, message, type, link) VALUES (?, ?, ?, ?, 'warning', '/admin/reports')",
                             (fa['id'], admin['assigned_club_id'], f"New Report ({rep_code}): {subject}", f"Reported by {admin['full_name']} ({admin['role']})."))
            conn.commit()
            flash(f"Report {rep_code} submitted successfully to Faculty Admin!", "success")
            conn.close()
            return redirect(url_for('submit_report_issue'))

    my_reports = conn.execute("SELECT r.*, c.name as club_name FROM reports_issues r LEFT JOIN clubs c ON r.club_id = c.id WHERE r.reported_by_admin_id = ? ORDER BY r.created_at DESC", (admin['id'],)).fetchall()
    club = conn.execute("SELECT * FROM clubs WHERE id = ?", (admin['assigned_club_id'],)).fetchone() if admin['assigned_club_id'] else None
    unread_notif_count = conn.execute("SELECT COUNT(*) as cnt FROM notifications WHERE admin_id = ? AND is_read = 0", (admin['id'],)).fetchone()['cnt']
    conn.close()
    return render_template('submit_report.html',
                           admin=admin, club=club, unread_notif_count=unread_notif_count,
                           active_page='reports', my_reports=my_reports)


# -------------------------------------------------------------
# PRESIDENT CANDIDACY APPLICATION & INTERVIEW SCHEDULING (FACULTY)
# -------------------------------------------------------------

@app.route('/apply-president')
def apply_president_page():
    """Form for students to submit President Candidacy with Resume."""
    conn = get_db_connection()
    clubs = conn.execute("SELECT * FROM clubs ORDER BY name ASC").fetchall()
    student = None
    if 'student_id' in session:
        student = conn.execute("SELECT * FROM students WHERE id = ?", (session['student_id'],)).fetchone()
    conn.close()
    return render_template('apply_president.html', clubs=clubs, student=student)


@app.route('/apply-president/submit', methods=['POST'])
def submit_president_candidacy():
    """Handle President Candidacy submission and resume upload."""
    club_id = request.form.get('club_id')
    candidate_name = request.form.get('candidate_name')
    candidate_prn = request.form.get('candidate_prn')
    candidate_email = request.form.get('candidate_email')
    candidate_phone = request.form.get('candidate_phone')
    candidate_department = request.form.get('candidate_department')
    candidate_year = request.form.get('candidate_year')
    vision_statement = request.form.get('vision_statement')
    past_leadership_experience = request.form.get('past_leadership_experience')
    planned_club_initiatives = request.form.get('planned_club_initiatives')

    # Resume handling
    resume_file = request.files.get('resume_file')
    saved_filename = None
    saved_path = None
    if resume_file and resume_file.filename:
        filename = secure_filename(f"pres_{candidate_prn}_{resume_file.filename}")
        upload_dir = get_upload_dir('resumes')
        full_dest = os.path.join(upload_dir, filename)
        resume_file.save(full_dest)
        saved_filename = filename
        saved_path = f"static/uploads/resumes/{filename}"

    conn = get_db_connection()
    conn.execute("""
        INSERT INTO president_applications (
            club_id, candidate_name, candidate_prn, candidate_email, candidate_phone,
            candidate_department, candidate_year, vision_statement,
            past_leadership_experience, planned_club_initiatives,
            resume_filename, resume_path, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Under Review')
    """, (club_id, candidate_name, candidate_prn, candidate_email, candidate_phone,
          candidate_department, candidate_year, vision_statement,
          past_leadership_experience, planned_club_initiatives,
          saved_filename, saved_path))

    club = conn.execute("SELECT name FROM clubs WHERE id = ?", (club_id,)).fetchone()
    club_name = club['name'] if club else f"Club #{club_id}"

    # Notification to Faculty Admin & sync into unified volunteer_applications pipeline
    student_row = None
    if session.get('student_id'):
        student_row = conn.execute("SELECT * FROM students WHERE id = ?", (session['student_id'],)).fetchone()
    if not student_row and (candidate_email or candidate_prn):
        student_row = conn.execute(
            "SELECT * FROM students WHERE LOWER(email) = LOWER(?) OR UPPER(roll_no) = UPPER(?)",
            ((candidate_email or '').strip(), (candidate_prn or '').strip())
        ).fetchone()
    if student_row and club:
        dup_pres = conn.execute(
            "SELECT id FROM volunteer_applications WHERE student_id = ? AND club_id = ? AND applied_position = 'President' AND status != 'Rejected'",
            (student_row['id'], club['id'])
        ).fetchone()
        if not dup_pres:
            approver_id, authority_role = resolve_application_approver(conn, club['id'], 'President', None)
            norm_y = normalize_academic_year(candidate_year or student_row['year'])
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO volunteer_applications (
                    student_id, club_id, position_id, coordinator_id, assigned_approver_id,
                    status, applied_position, approving_authority_role, student_year_normalized,
                    preferred_position, academic_year, department, prn_number, roll_number,
                    branch, division, applicant_photo, resume_filename, resume_path,
                    skills, experience, why_join_club, additional_info, viewed_by_coordinator
                ) VALUES (?, ?, NULL, NULL, ?, 'Pending', 'President', ?, ?, 'Club President', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """, (student_row['id'], club['id'], approver_id, authority_role, norm_y,
                  norm_y, candidate_department or student_row['department'], student_row['roll_no'], student_row['class_roll_no'],
                  student_row['branch'] or student_row['department'], student_row['division'], student_row['profile_picture'],
                  saved_filename or student_row['resume_filename'], saved_path or student_row['resume_url'],
                  past_leadership_experience or '', past_leadership_experience or '',
                  vision_statement or 'Club President Candidacy', planned_club_initiatives or ''))
            new_app_id = cur.lastrowid
            app_code = f"APP-2026-{club['id']}-{new_app_id:04d}"
            conn.execute("UPDATE volunteer_applications SET application_code = ? WHERE id = ?", (app_code, new_app_id))
            log_app_history(conn, new_app_id, 'Pending', f"Applied for Club President in {club_name}", 'Student', student_row['id'])
            _route_new_application_notifications(conn, student_row, club['id'], club_name, 'President', app_code, authority_role, approver_id=approver_id, new_app_id=new_app_id)

    conn.execute("""
        INSERT INTO audit_logs (actor_name, actor_role, action, details)
        VALUES (?, 'Student Candidate', 'Applied for Club President', ?)
    """, (candidate_name, f"Candidate {candidate_name} submitted President application for {club_name}"))

    conn.commit()
    conn.close()

    flash(f"President Candidacy application for {club_name} submitted successfully! Faculty Admin will review and schedule an interview.", "success")
    if session.get('student_id'):
        return redirect(url_for('my_applications_page'))
    return redirect(url_for('unified_login'))


@app.route('/faculty-admin/president-applications/<int:app_id>/schedule', methods=['POST'])
@admin_required
def faculty_schedule_president_interview(app_id):
    """Faculty Admin sets interview date, time, venue, and instructions."""

    interview_date = request.form.get('interview_date')
    interview_time = request.form.get('interview_time')
    interview_venue = request.form.get('interview_venue')
    faculty_instructions = request.form.get('faculty_instructions')

    conn = get_db_connection()
    cand = conn.execute("SELECT * FROM president_applications WHERE id = ?", (app_id,)).fetchone()
    if not cand:
        conn.close()
        flash("Candidate application not found.", "danger")
        return redirect(request.referrer or url_for('admin_presidents'))

    conn.execute("""
        UPDATE president_applications
        SET interview_date = ?, interview_time = ?, interview_venue = ?, faculty_instructions = ?, status = 'Interview Scheduled', updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
    """, (interview_date, interview_time, interview_venue, faculty_instructions, app_id))

    # Audit log
    conn.execute("""
        INSERT INTO audit_logs (actor_name, actor_role, action, details)
        VALUES (?, 'Faculty Admin', 'Scheduled President Interview', ?)
    """, (session.get('admin_name', 'Faculty Admin'), f"Scheduled interview for {cand['candidate_name']} on {interview_date} at {interview_time}"))

    conn.commit()
    conn.close()
    flash(f"Interview scheduled for {cand['candidate_name']} on {interview_date} at {interview_time} with instructions saved!", "success")
    return redirect(request.referrer or url_for('admin_presidents'))


@app.route('/faculty-admin/president-applications/<int:app_id>/appoint', methods=['POST'])
@admin_required
def faculty_appoint_candidate_as_president(app_id):
    """Faculty Admin officially appoints candidate as Club President after review/interview."""

    conn = get_db_connection()
    cand = conn.execute("SELECT * FROM president_applications WHERE id = ?", (app_id,)).fetchone()
    if not cand:
        conn.close()
        flash("Candidate record not found.", "danger")
        return redirect(request.referrer or url_for('admin_presidents'))

    club_id = cand['club_id']
    username = f"president_club{club_id}"
    hashed_pwd = generate_password_hash("president123")

    # Deactivate existing President for this club and preserve appointment history
    conn.execute("UPDATE admins SET status = 'Inactive' WHERE assigned_club_id = ? AND role = 'Club President'", (club_id,))
    conn.execute("UPDATE leadership_appointments SET status = 'Replaced', ended_at = CURRENT_TIMESTAMP WHERE club_id = ? AND role = 'Club President' AND status = 'Active'", (club_id,))

    # Insert or update President in admins table
    existing = conn.execute("SELECT id FROM admins WHERE username = ?", (username,)).fetchone()
    if existing:
        conn.execute("""
            UPDATE admins
            SET full_name = ?, email = ?, password = ?, assigned_club_id = ?, status = 'Active', appointed_by = ?,
                department = ?, academic_year = ?, roll_no = ?, phone = ?, responsibility = 'Club Head & Executive Council', appointed_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (cand['candidate_name'], cand['candidate_email'], hashed_pwd, club_id, session.get('admin_id', 1),
              cand['candidate_department'], cand['candidate_year'], cand['candidate_prn'], cand['candidate_phone'], existing['id']))
        new_pid = existing['id']
    else:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO admins (username, password, full_name, email, role, assigned_club_id, status, appointed_by,
                                department, academic_year, roll_no, phone, responsibility, appointed_at)
            VALUES (?, ?, ?, ?, 'Club President', ?, 'Active', ?, ?, ?, ?, ?, 'Club Head & Executive Council', CURRENT_TIMESTAMP)
        """, (username, hashed_pwd, cand['candidate_name'], cand['candidate_email'], club_id, session.get('admin_id', 1),
              cand['candidate_department'], cand['candidate_year'], cand['candidate_prn'], cand['candidate_phone']))
        new_pid = cur.lastrowid

    conn.execute("""
        INSERT INTO leadership_appointments (
            club_id, admin_id, member_name, email, department, academic_year, roll_no,
            role, responsibility, appointed_by, status, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Club President', 'Club Head & Executive Council', ?, 'Active', 'Appointed via Candidacy Application')
    """, (club_id, new_pid, cand['candidate_name'], cand['candidate_email'],
          cand['candidate_department'], cand['candidate_year'], cand['candidate_prn'], session.get('admin_id', 1)))

    conn.execute("""
        INSERT INTO notifications (admin_id, club_id, title, message, type, link)
        VALUES (?, ?, 'Appointed as Club President!', ?, 'success', '/president/dashboard')
    """, (new_pid, club_id, f"Congratulations {cand['candidate_name']}! Your candidacy was approved and you are appointed Club President."))

    # Mark application as Appointed
    conn.execute("""
        UPDATE president_applications
        SET status = 'Appointed as President', updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
    """, (app_id,))

    conn.execute("""
        INSERT INTO audit_logs (actor_name, actor_role, user_id, action, details, related_club_id)
        VALUES (?, 'Faculty Admin', ?, 'Officially Appointed President', ?, ?)
    """, (session.get('admin_name', 'Faculty Admin'), session.get('admin_id'),
          f"Appointed {cand['candidate_name']} as President for Club ID #{club_id}", club_id))

    conn.commit()
    conn.close()

    flash(f"Congratulations! {cand['candidate_name']} is officially appointed as Club President. Credentials: {username} / president123", "success")
    return redirect(request.referrer or url_for('admin_presidents'))


@app.route('/static/uploads/<path:filename>')
def serve_uploaded_static(filename):
    """Serve uploaded files from temp uploads (on Vercel) or bundled static/uploads."""
    tmp_path = os.path.join(tempfile.gettempdir(), 'uploads', filename)
    if os.path.exists(tmp_path):
        return send_from_directory(os.path.dirname(tmp_path), os.path.basename(tmp_path))
    static_uploads_dir = os.path.join(app.root_path, 'static', 'uploads')
    return send_from_directory(static_uploads_dir, filename)


@app.route('/health')
def health_check():
    """Health check endpoint to verify app and SQLite database status."""
    try:
        conn = get_db_connection()
        clubs_count = conn.execute("SELECT COUNT(*) as cnt FROM clubs").fetchone()['cnt']
        conn.close()
        return jsonify({'status': 'ok', 'vercel': IS_VERCEL, 'clubs': clubs_count}), 200
    except Exception as exc:
        return jsonify({'status': 'error', 'error': str(exc)}), 500


# Ensure database schema exists even under WSGI (Vercel / Gunicorn)
ensure_db_initialized()

if __name__ == '__main__':
    init_db()
    print("Starting College Club Management System on http://127.0.0.1:5000 ...")
    app.run(debug=True, port=5000)
