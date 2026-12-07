import sqlite3
import os
import re
import shutil
import tempfile
from werkzeug.security import generate_password_hash

IS_VERCEL = bool(os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'))
SOURCE_DB_PATH = os.path.join(os.path.dirname(__file__), 'club_system.db')
ROOT_DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'club_system.db')
DB_PATH = os.path.join(tempfile.gettempdir(), 'club_system.db') if IS_VERCEL else SOURCE_DB_PATH
_SCHEMA_VERIFIED = False


def ensure_db_initialized():
    """Ensure the SQLite database exists and has its schema initialized (Vercel-safe)."""
    global _SCHEMA_VERIFIED
    if _SCHEMA_VERIFIED and os.path.exists(DB_PATH):
        return

    if IS_VERCEL and not os.path.exists(DB_PATH):
        for candidate in (SOURCE_DB_PATH, ROOT_DB_PATH):
            if os.path.exists(candidate):
                shutil.copy2(candidate, DB_PATH)
                break

    if not os.path.exists(DB_PATH):
        init_db()
    else:
        check_conn = sqlite3.connect(DB_PATH)
        check_conn.row_factory = sqlite3.Row
        try:
            has_clubs = check_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clubs'"
            ).fetchone()
            has_prn = False
            has_approver_col = False
            if has_clubs:
                cols = {r[1] for r in check_conn.execute("PRAGMA table_info(students)").fetchall()}
                has_prn = 'prn_number' in cols
                va_cols = {r[1] for r in check_conn.execute("PRAGMA table_info(volunteer_applications)").fetchall()}
                has_interviews_tbl = bool(check_conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_interviews'"
                ).fetchone())
                has_approver_col = (
                    'assigned_approver_id' in va_cols
                    and 'evaluated_by_id' in va_cols
                    and 'decision_timestamp' in va_cols
                    and 'interviewer_id' in va_cols
                    and 'final_selection_authority_id' in va_cols
                    and has_interviews_tbl
                    and bool(check_conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='authority_club_assignments'"
                    ).fetchone())
                )
        finally:
            check_conn.close()
        if not has_clubs or not has_prn:
            init_db()
        else:
            mig_conn = _raw_db_connection()
            try:
                if not has_approver_col:
                    migrate_columns(mig_conn)
                else:
                    needs_auth = mig_conn.execute("""
                        SELECT 1 FROM clubs c
                        WHERE NOT EXISTS (
                            SELECT 1 FROM authority_club_assignments aca
                            JOIN admins a ON aca.admin_id = a.id
                            WHERE aca.club_id = c.id AND aca.role IN ('Club Coordinator', 'Coordinator') AND a.status = 'Active'
                        )
                        OR NOT EXISTS (
                            SELECT 1 FROM authority_club_assignments aca
                            JOIN admins a ON aca.admin_id = a.id
                            WHERE aca.club_id = c.id AND aca.role IN ('Club Secretary', 'Secretary') AND a.status = 'Active'
                        )
                        OR NOT EXISTS (
                            SELECT 1 FROM authority_club_assignments aca
                            JOIN admins a ON aca.admin_id = a.id
                            WHERE aca.club_id = c.id AND aca.role IN ('Club President', 'President') AND a.status = 'Active'
                        )
                        LIMIT 1
                    """).fetchone()
                    needs_backfill = mig_conn.execute("""
                        SELECT 1 FROM volunteer_applications
                        WHERE assigned_approver_id IS NULL OR approving_authority_role IS NULL
                        LIMIT 1
                    """).fetchone()
                    if needs_auth or needs_backfill:
                        ensure_club_authorities(mig_conn)
                        sync_and_merge_technical_coding_authorities(mig_conn)
                        backfill_application_routing(mig_conn)
            finally:
                mig_conn.close()

    _SCHEMA_VERIFIED = True


def _raw_db_connection():
    """Opens a SQLite connection without triggering auto-init (used by init_db)."""
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_db_connection():
    """Returns a connection to the SQLite database with dict-like row access."""
    ensure_db_initialized()
    return _raw_db_connection()


def init_db():
    """Initializes and migrates all tables to support full VIT Pune Club System specifications."""
    conn = _raw_db_connection()
    cursor = conn.cursor()

    # Execute complete schema DDL first so fresh deployments (e.g. Vercel /tmp) get all 33+ tables & columns
    schema_path = os.path.join(os.path.dirname(__file__), 'schema.sql')
    if os.path.exists(schema_path):
        with open(schema_path, 'r', encoding='utf-8') as sf:
            conn.executescript(sf.read())
        conn.commit()

    # 1. Admins & Coordinators table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS admins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            full_name TEXT NOT NULL,
            email TEXT NOT NULL,
            role TEXT DEFAULT 'Admin', -- Admin, Coordinator
            assigned_club_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 2. Students table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS students (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            roll_no TEXT UNIQUE NOT NULL,
            department TEXT NOT NULL,
            year TEXT NOT NULL,
            phone TEXT NOT NULL,
            skills TEXT,
            interests TEXT,
            profile_picture TEXT,
            resume_url TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 3. Clubs table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS clubs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            category TEXT NOT NULL,
            club_type TEXT DEFAULT 'Club', -- Club, Team, Chapter, Committee, Initiative, Activity
            description TEXT NOT NULL,
            objectives TEXT,
            activities TEXT,
            skills_required TEXT,
            eligibility TEXT,
            faculty_coordinator TEXT NOT NULL,
            faculty_phone TEXT,
            student_coordinator TEXT NOT NULL,
            student_phone TEXT,
            email TEXT,
            instagram_url TEXT,
            verification_status TEXT DEFAULT 'Verified Active', -- Verified Active, Historical, Needs Verification
            meeting_schedule TEXT,
            icon TEXT DEFAULT 'fa-users',
            image_url TEXT,
            banner_gradient TEXT,
            established_year TEXT DEFAULT '2020',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 4. Club Registrations / Applications table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS club_registrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            club_id INTEGER NOT NULL,
            status TEXT DEFAULT 'Submitted', 
            -- Draft, Submitted, Under Review, Shortlisted, Interview Scheduled, Selected, Rejected, Waitlisted, Withdrawn
            reason TEXT,
            skills TEXT,
            interests TEXT,
            past_experience TEXT,
            portfolio_url TEXT,
            test_score REAL,
            interview_score REAL,
            coordinator_remarks TEXT,
            interview_date TEXT,
            interview_time TEXT,
            interview_venue TEXT,
            interview_notes TEXT,
            membership_number TEXT,
            membership_role TEXT DEFAULT 'Core Member',
            validity_period TEXT DEFAULT '2026-2027',
            digital_card_activated INTEGER DEFAULT 0,
            registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (club_id) REFERENCES clubs(id) ON DELETE CASCADE,
            UNIQUE(student_id, club_id)
        )
    ''')

    # 5. Events table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            date TEXT NOT NULL,
            time TEXT NOT NULL,
            venue TEXT NOT NULL,
            description TEXT NOT NULL,
            speaker TEXT,
            banner_icon TEXT DEFAULT 'fa-calendar-star',
            capacity INTEGER DEFAULT 100,
            status TEXT DEFAULT 'Upcoming', -- Upcoming, Completed, Cancelled
            qr_code_token TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (club_id) REFERENCES clubs(id) ON DELETE CASCADE
        )
    ''')

    # 6. Event Registrations table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS event_registrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            event_id INTEGER NOT NULL,
            attendance_status TEXT DEFAULT 'Registered', -- Registered, Present, Absent, Waitlisted
            attendance_marked_at TIMESTAMP,
            feedback TEXT,
            rating INTEGER,
            registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,
            UNIQUE(student_id, event_id)
        )
    ''')

    # 7. Notifications table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            type TEXT DEFAULT 'info', -- success, warning, info, reminder
            is_read INTEGER DEFAULT 0,
            link TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
        )
    ''')

    # 8. Notices / System Announcements table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            posted_by TEXT DEFAULT 'Admin',
            target_audience TEXT DEFAULT 'All', -- All, Students, Coordinators
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 9. Audit Logs table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_name TEXT NOT NULL,
            actor_role TEXT NOT NULL,
            action TEXT NOT NULL,
            details TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    conn.commit()

    # Safely migrate existing tables if columns are missing
    migrate_columns(conn)

    # Seed Admin & Coordinator accounts
    seed_accounts(conn)

    # Seed VIT Pune Official Clubs
    seed_vit_clubs(conn)

    # Seed Sample Events
    seed_events(conn)

    # Seed Demo Student and Applications
    seed_students_and_apps(conn)

    # Ensure every club has assigned Coordinator, Secretary, and President, merge Tech+Coding, and backfill routing
    ensure_club_authorities(conn)
    sync_and_merge_technical_coding_authorities(conn)
    backfill_application_routing(conn)

    conn.close()

def migrate_columns(conn):
    """Ensures existing SQLite databases get new columns without data loss."""
    cursor = conn.cursor()
    
    # Check students columns
    student_cols = [c[1] for c in cursor.execute("PRAGMA table_info(students)").fetchall()]
    if 'skills' not in student_cols:
        cursor.execute("ALTER TABLE students ADD COLUMN skills TEXT")
    if 'interests' not in student_cols:
        cursor.execute("ALTER TABLE students ADD COLUMN interests TEXT")
    if 'profile_picture' not in student_cols:
        cursor.execute("ALTER TABLE students ADD COLUMN profile_picture TEXT")
    if 'resume_url' not in student_cols:
        cursor.execute("ALTER TABLE students ADD COLUMN resume_url TEXT")

    # Check clubs columns
    club_cols = [c[1] for c in cursor.execute("PRAGMA table_info(clubs)").fetchall()]
    if 'club_type' not in club_cols:
        cursor.execute("ALTER TABLE clubs ADD COLUMN club_type TEXT DEFAULT 'Club'")
    if 'objectives' not in club_cols:
        cursor.execute("ALTER TABLE clubs ADD COLUMN objectives TEXT")
    if 'activities' not in club_cols:
        cursor.execute("ALTER TABLE clubs ADD COLUMN activities TEXT")
    if 'skills_required' not in club_cols:
        cursor.execute("ALTER TABLE clubs ADD COLUMN skills_required TEXT")
    if 'eligibility' not in club_cols:
        cursor.execute("ALTER TABLE clubs ADD COLUMN eligibility TEXT")
    if 'instagram_url' not in club_cols:
        cursor.execute("ALTER TABLE clubs ADD COLUMN instagram_url TEXT")
    if 'verification_status' not in club_cols:
        cursor.execute("ALTER TABLE clubs ADD COLUMN verification_status TEXT DEFAULT 'Verified Active'")

    # Check admins columns
    admin_cols = [c[1] for c in cursor.execute("PRAGMA table_info(admins)").fetchall()]
    if 'role' not in admin_cols:
        cursor.execute("ALTER TABLE admins ADD COLUMN role TEXT DEFAULT 'Admin'")
    if 'assigned_club_id' not in admin_cols:
        cursor.execute("ALTER TABLE admins ADD COLUMN assigned_club_id INTEGER")

    # Check club_registrations columns
    cr_cols = [c[1] for c in cursor.execute("PRAGMA table_info(club_registrations)").fetchall()]
    if 'portfolio_url' not in cr_cols:
        cursor.execute("ALTER TABLE club_registrations ADD COLUMN portfolio_url TEXT")
    if 'test_score' not in cr_cols:
        cursor.execute("ALTER TABLE club_registrations ADD COLUMN test_score REAL")
    if 'interview_score' not in cr_cols:
        cursor.execute("ALTER TABLE club_registrations ADD COLUMN interview_score REAL")
    if 'coordinator_remarks' not in cr_cols:
        cursor.execute("ALTER TABLE club_registrations ADD COLUMN coordinator_remarks TEXT")
    if 'membership_number' not in cr_cols:
        cursor.execute("ALTER TABLE club_registrations ADD COLUMN membership_number TEXT")
    if 'membership_role' not in cr_cols:
        cursor.execute("ALTER TABLE club_registrations ADD COLUMN membership_role TEXT DEFAULT 'Core Member'")
    if 'validity_period' not in cr_cols:
        cursor.execute("ALTER TABLE club_registrations ADD COLUMN validity_period TEXT DEFAULT '2026-2027'")
    if 'digital_card_activated' not in cr_cols:
        cursor.execute("ALTER TABLE club_registrations ADD COLUMN digital_card_activated INTEGER DEFAULT 0")

    # Check events columns
    event_cols = [c[1] for c in cursor.execute("PRAGMA table_info(events)").fetchall()]
    if 'qr_code_token' not in event_cols:
        cursor.execute("ALTER TABLE events ADD COLUMN qr_code_token TEXT")

    # Check event_registrations columns
    er_cols = [c[1] for c in cursor.execute("PRAGMA table_info(event_registrations)").fetchall()]
    if 'attendance_status' not in er_cols:
        cursor.execute("ALTER TABLE event_registrations ADD COLUMN attendance_status TEXT DEFAULT 'Registered'")
    if 'attendance_marked_at' not in er_cols:
        cursor.execute("ALTER TABLE event_registrations ADD COLUMN attendance_marked_at TIMESTAMP")
    if 'feedback' not in er_cols:
        cursor.execute("ALTER TABLE event_registrations ADD COLUMN feedback TEXT")
    if 'rating' not in er_cols:
        cursor.execute("ALTER TABLE event_registrations ADD COLUMN rating INTEGER")

    # Check volunteer_applications columns for strict club-wise routing, interviews & selection tracking
    va_cols = [c[1] for c in cursor.execute("PRAGMA table_info(volunteer_applications)").fetchall()]
    for col_name, col_type in [
        ('assigned_approver_id', 'INTEGER'),
        ('evaluated_by_id', 'INTEGER'),
        ('decision_timestamp', 'TIMESTAMP'),
        ('interviewer_id', 'INTEGER'),
        ('interviewer_name', 'TEXT'),
        ('interview_remarks', 'TEXT'),
        ('interview_scheduled_at', 'TIMESTAMP'),
        ('final_selection_authority_id', 'INTEGER'),
        ('final_selection_authority', 'TEXT'),
        ('selection_date', 'TIMESTAMP'),
        ('final_remarks', 'TEXT'),
    ]:
        if col_name not in va_cols:
            cursor.execute(f"ALTER TABLE volunteer_applications ADD COLUMN {col_name} {col_type}")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS authority_club_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER NOT NULL,
            club_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            is_primary INTEGER DEFAULT 0,
            assigned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(admin_id, club_id, role),
            FOREIGN KEY (admin_id) REFERENCES admins(id) ON DELETE CASCADE,
            FOREIGN KEY (club_id) REFERENCES clubs(id) ON DELETE CASCADE
        )
    ''')

    # Dedicated normalized interview schedules & results table linked to application, student, club, and interviewer
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS application_interviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            club_id INTEGER NOT NULL,
            interviewer_id INTEGER NOT NULL,
            interviewer_name TEXT NOT NULL,
            interview_date TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            interview_mode TEXT NOT NULL,
            meeting_link TEXT,
            venue TEXT,
            instructions TEXT,
            remarks TEXT,
            status TEXT DEFAULT 'Scheduled',
            selection_result TEXT,
            final_remarks TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (application_id) REFERENCES volunteer_applications(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (club_id) REFERENCES clubs(id) ON DELETE CASCADE,
            FOREIGN KEY (interviewer_id) REFERENCES admins(id) ON DELETE CASCADE
        )
    ''')

    conn.commit()
    ensure_club_authorities(conn)
    sync_and_merge_technical_coding_authorities(conn)
    backfill_application_routing(conn)


AUTHORITY_ROLE_MAP = {
    'Volunteer': 'Coordinator',
    'Club Volunteer': 'Coordinator',
    'Coordinator': 'Secretary',
    'Secretary': 'President',
    'President': 'Faculty Admin',
}

ROLE_VARIANTS = {
    'Coordinator': ('Club Coordinator', 'Coordinator'),
    'Secretary': ('Club Secretary', 'Secretary'),
    'President': ('Club President', 'President'),
}


def normalize_authority_role(role_str):
    r = (role_str or '').strip().lower()
    if 'coordinator' in r:
        return 'Coordinator'
    if 'secretary' in r:
        return 'Secretary'
    if 'president' in r:
        return 'President'
    if 'faculty' in r or r == 'admin':
        return 'Faculty Admin'
    return ''


def _sync_base_club_assignments(conn):
    """Ensure every active club authority with assigned_club_id or secretary_club_assignments has a row in authority_club_assignments."""
    cursor = conn.cursor()
    has_aca = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='authority_club_assignments'"
    ).fetchone()
    if not has_aca:
        return
    for row in cursor.execute(
        "SELECT id, assigned_club_id, role FROM admins WHERE status = 'Active' AND assigned_club_id IS NOT NULL"
    ).fetchall():
        norm = normalize_authority_role(row[2])
        if norm in ('Coordinator', 'Secretary', 'President'):
            cursor.execute("""
                INSERT OR IGNORE INTO authority_club_assignments (admin_id, club_id, role, is_primary)
                VALUES (?, ?, ?, 1)
            """, (row[0], row[1], norm))

    if cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='secretary_club_assignments'").fetchone():
        for row in cursor.execute("""
            SELECT sca.secretary_id, sca.club_id
            FROM secretary_club_assignments sca
            JOIN admins a ON sca.secretary_id = a.id
            WHERE a.status = 'Active'
        """).fetchall():
            cursor.execute("""
                INSERT OR IGNORE INTO authority_club_assignments (admin_id, club_id, role, is_primary)
                VALUES (?, ?, 'Secretary', 0)
            """, (row[0], row[1]))
    conn.commit()


def get_authority_clubs(conn, admin):
    """Return all Club rows managed by an authority using many-to-many assignments without duplicates."""
    if not admin:
        return []
    admin_id = admin['id'] if isinstance(admin, sqlite3.Row) else admin.get('id')
    role_raw = admin['role'] if isinstance(admin, sqlite3.Row) else admin.get('role')
    norm = normalize_authority_role(role_raw)
    if norm not in ('Coordinator', 'Secretary', 'President'):
        return []

    has_aca = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='authority_club_assignments'"
    ).fetchone()
    if has_aca:
        rows = conn.execute("""
            SELECT DISTINCT c.*
            FROM clubs c
            LEFT JOIN authority_club_assignments aca ON aca.club_id = c.id AND aca.admin_id = ? AND aca.role = ?
            LEFT JOIN secretary_club_assignments sca ON sca.club_id = c.id AND sca.secretary_id = ? AND ? = 'Secretary'
            WHERE aca.id IS NOT NULL
               OR sca.id IS NOT NULL
               OR c.id = (SELECT assigned_club_id FROM admins WHERE id = ? AND status = 'Active')
            ORDER BY c.id ASC
        """, (admin_id, norm, admin_id, norm, admin_id)).fetchall()
    else:
        rows = conn.execute("""
            SELECT c.* FROM clubs c
            WHERE c.id = (SELECT assigned_club_id FROM admins WHERE id = ? AND status = 'Active')
            ORDER BY c.id ASC
        """, (admin_id,)).fetchall()
    return rows


def get_authority_club_ids(conn, admin):
    return [c['id'] for c in get_authority_clubs(conn, admin)]


def sync_and_merge_technical_coding_authorities(conn):
    """Merge duplicate Technical Club & Coding Club Coordinator/Secretary/President logins into one unified login per role."""
    cursor = conn.cursor()
    _sync_base_club_assignments(conn)

    tc = cursor.execute("""
        SELECT id, name FROM clubs
        WHERE LOWER(name) IN ('technical club', 'trf (technical research forum)')
        ORDER BY CASE WHEN LOWER(name) = 'technical club' THEN 0 ELSE 1 END, id ASC
        LIMIT 1
    """).fetchone()
    cc = cursor.execute("""
        SELECT id, name FROM clubs
        WHERE LOWER(name) IN ('coding club', 'coding club vit pune')
        ORDER BY CASE WHEN LOWER(name) = 'coding club' THEN 0 ELSE 1 END, id ASC
        LIMIT 1
    """).fetchone()
    if not (tc and cc):
        return

    tc_id, tc_name = tc[0], tc[1]
    cc_id, cc_name = cc[0], cc[1]
    pair_ids = (tc_id, cc_id)

    role_specs = [
        ('Coordinator', ('Club Coordinator', 'Coordinator'), 'coord_cc', 'Priya Joshi (Coordinator, Technical & Coding Clubs)', 'Club Coordinator'),
        ('Secretary', ('Club Secretary', 'Secretary'), 'secretary_cc', 'Rohan Kulkarni (Secretary, Technical & Coding Clubs)', 'Club Secretary'),
        ('President', ('Club President', 'President'), 'president_cc', 'Aman Verma (President, Technical & Coding Clubs)', 'Club President'),
    ]

    for norm_role, variants, preferred_username, merged_full_name, canonical_role in role_specs:
        v_ph = ",".join("?" for _ in variants)
        # Find preferred primary account, or any active account on Coding/Technical club
        primary = cursor.execute(
            "SELECT * FROM admins WHERE username = ? LIMIT 1", (preferred_username,)
        ).fetchone()
        if not primary:
            primary = cursor.execute(f"""
                SELECT a.* FROM admins a
                WHERE a.role IN ({v_ph}) AND a.assigned_club_id IN (?, ?) AND a.status = 'Active'
                ORDER BY CASE WHEN a.assigned_club_id = ? THEN 0 ELSE 1 END, a.id ASC
                LIMIT 1
            """, (*variants, tc_id, cc_id, cc_id)).fetchone()
        if not primary:
            continue

        common_id = primary['id']
        cursor.execute("""
            UPDATE admins
            SET status = 'Active', role = ?, assigned_club_id = ?, full_name = ?
            WHERE id = ?
        """, (canonical_role, cc_id, merged_full_name, common_id))

        # Assign BOTH Technical Club and Coding Club to the unified login via many-to-many table
        for cid, is_prim in ((tc_id, 0), (cc_id, 1)):
            cursor.execute("""
                INSERT INTO authority_club_assignments (admin_id, club_id, role, is_primary)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(admin_id, club_id, role) DO UPDATE SET is_primary = excluded.is_primary
            """, (common_id, cid, norm_role, is_prim))

        if norm_role == 'Secretary':
            for cid in pair_ids:
                cursor.execute(
                    "INSERT OR IGNORE INTO secretary_club_assignments (secretary_id, club_id) VALUES (?, ?)",
                    (common_id, cid)
                )
                cursor.execute("UPDATE clubs SET secretary_id = ? WHERE id = ?", (common_id, cid))

        # Find all duplicate accounts for Technical Club or Coding Club in this role
        dup_rows = cursor.execute(f"""
            SELECT DISTINCT a.id FROM admins a
            WHERE a.id != ?
              AND a.role IN ({v_ph})
              AND (
                  a.assigned_club_id IN (?, ?)
                  OR a.id IN (SELECT aca.admin_id FROM authority_club_assignments aca WHERE aca.club_id IN (?, ?) AND aca.role = ?)
              )
        """, (common_id, *variants, tc_id, cc_id, tc_id, cc_id, norm_role)).fetchall()
        dup_ids = [d[0] for d in dup_rows]

        for old_id in dup_ids:
            # Preserve row in admins for audit/history FKs, mark status='Merged' so separate login is disabled
            cursor.execute(
                "UPDATE admins SET status = 'Merged' WHERE id = ? AND status = 'Active'",
                (old_id,)
            )
            # Clear many-to-many assignment links for the merged duplicate (keep only unified account active)
            cursor.execute("DELETE FROM authority_club_assignments WHERE admin_id = ? AND club_id IN (?, ?)", (old_id, tc_id, cc_id))
            if norm_role == 'Secretary':
                cursor.execute("DELETE FROM secretary_club_assignments WHERE secretary_id = ? AND club_id IN (?, ?)", (old_id, tc_id, cc_id))

            # Reassign operational references for Technical & Coding clubs to unified common_id (without touching historical text evaluated_by)
            if norm_role == 'Coordinator':
                cursor.execute("UPDATE volunteer_positions SET coordinator_id = ? WHERE club_id IN (?, ?) AND coordinator_id = ?", (common_id, tc_id, cc_id, old_id))
                cursor.execute("UPDATE volunteer_applications SET coordinator_id = ? WHERE club_id IN (?, ?) AND coordinator_id = ?", (common_id, tc_id, cc_id, old_id))
                cursor.execute("UPDATE volunteer_duties SET coordinator_id = ? WHERE club_id IN (?, ?) AND coordinator_id = ?", (common_id, tc_id, cc_id, old_id))
                cursor.execute("UPDATE secretary_instructions SET coordinator_id = ? WHERE club_id IN (?, ?) AND coordinator_id = ?", (common_id, tc_id, cc_id, old_id))
            elif norm_role == 'Secretary':
                cursor.execute("UPDATE volunteer_positions SET created_by_secretary_id = ? WHERE club_id IN (?, ?) AND created_by_secretary_id = ?", (common_id, tc_id, cc_id, old_id))
                cursor.execute("UPDATE secretary_instructions SET secretary_id = ? WHERE club_id IN (?, ?) AND secretary_id = ?", (common_id, tc_id, cc_id, old_id))
                cursor.execute("UPDATE events SET created_by_secretary_id = ? WHERE club_id IN (?, ?) AND created_by_secretary_id = ?", (common_id, tc_id, cc_id, old_id))
            elif norm_role == 'President':
                cursor.execute("UPDATE president_instructions SET president_admin_id = ? WHERE club_id IN (?, ?) AND president_admin_id = ?", (common_id, tc_id, cc_id, old_id))
                cursor.execute("UPDATE club_registration_requests SET president_admin_id = ? WHERE president_admin_id = ?", (common_id, old_id))

            cursor.execute("""
                UPDATE volunteer_applications
                SET assigned_approver_id = ?
                WHERE club_id IN (?, ?) AND assigned_approver_id = ?
            """, (common_id, tc_id, cc_id, old_id))
            cursor.execute("""
                UPDATE volunteer_applications
                SET interviewer_id = ?
                WHERE club_id IN (?, ?) AND interviewer_id = ?
            """, (common_id, tc_id, cc_id, old_id))
            cursor.execute("""
                UPDATE application_interviews
                SET interviewer_id = ?
                WHERE club_id IN (?, ?) AND interviewer_id = ?
            """, (common_id, tc_id, cc_id, old_id))
            cursor.execute("""
                UPDATE volunteer_positions
                SET published_by_admin_id = ?
                WHERE club_id IN (?, ?) AND published_by_admin_id = ?
            """, (common_id, tc_id, cc_id, old_id))
            cursor.execute("""
                UPDATE events
                SET submitted_by_admin_id = ?
                WHERE club_id IN (?, ?) AND submitted_by_admin_id = ?
            """, (common_id, tc_id, cc_id, old_id))
            cursor.execute("""
                UPDATE notifications
                SET admin_id = ?
                WHERE club_id IN (?, ?) AND admin_id = ?
            """, (common_id, tc_id, cc_id, old_id))
            cursor.execute("""
                UPDATE messages
                SET receiver_admin_id = ?
                WHERE club_id IN (?, ?) AND receiver_admin_id = ?
            """, (common_id, tc_id, cc_id, old_id))

    conn.commit()


def ensure_club_authorities(conn):
    """Idempotently ensure every club has an active Coordinator, Secretary, and President without altering existing active leaders."""
    cursor = conn.cursor()
    has_admins = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admins'"
    ).fetchone()
    has_clubs = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clubs'"
    ).fetchone()
    if not (has_admins and has_clubs):
        return

    clubs = cursor.execute(
        "SELECT id, name, faculty_coordinator, student_coordinator, email, secretary_id FROM clubs ORDER BY id ASC"
    ).fetchall()

    def _unique_username(base):
        candidate = base
        idx = 2
        while cursor.execute("SELECT 1 FROM admins WHERE username = ?", (candidate,)).fetchone():
            candidate = f"{base}_{idx}"
            idx += 1
        return candidate

    coord_pw = generate_password_hash('coord123')
    sec_pw = generate_password_hash('secretary123')
    pres_pw = generate_password_hash('president123')

    for club in clubs:
        cid = club[0]
        cname = club[1] or f"Club {cid}"
        fac_name = (club[2] or '').strip()
        stu_name = (club[3] or '').strip()
        slug = re.sub(r'[^a-z0-9]+', '', cname.lower())[:10] or f"club{cid}"

        # 1. Club Coordinator
        has_coord = cursor.execute("""
            SELECT a.id FROM admins a
            LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'Coordinator'
            WHERE a.status = 'Active'
              AND (aca.id IS NOT NULL OR (a.assigned_club_id = ? AND a.role IN ('Club Coordinator', 'Coordinator')))
            LIMIT 1
        """, (cid, cid)).fetchone()
        if not has_coord:
            base_coord = "coord_cc" if cid in (1, 2) else f"coord_{slug}_{cid}"
            uname = _unique_username(base_coord)
            full_name = f"{fac_name} (Coordinator, {cname})" if fac_name and len(fac_name) > 2 else f"{cname} Coordinator"
            email = f"{uname}@vit.edu"
            cursor.execute("""
                INSERT INTO admins (username, password, full_name, email, role, assigned_club_id, status)
                VALUES (?, ?, ?, ?, 'Club Coordinator', ?, 'Active')
            """, (uname, coord_pw, full_name, email, cid))
            new_cid = cursor.lastrowid
            cursor.execute("INSERT OR IGNORE INTO authority_club_assignments (admin_id, club_id, role, is_primary) VALUES (?, ?, 'Coordinator', 1)", (new_cid, cid))

        # 2. Club Secretary
        has_sec = cursor.execute("""
            SELECT a.id FROM admins a
            LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'Secretary'
            WHERE a.status = 'Active'
              AND (aca.id IS NOT NULL OR (a.assigned_club_id = ? AND a.role IN ('Club Secretary', 'Secretary')))
            LIMIT 1
        """, (cid, cid)).fetchone()
        if not has_sec:
            base_sec = "secretary_cc" if cid in (1, 2) else f"sec_{slug}_{cid}"
            uname = _unique_username(base_sec)
            full_name = f"{cname} Secretary"
            email = f"{uname}@vit.edu"
            cursor.execute("""
                INSERT INTO admins (username, password, full_name, email, role, assigned_club_id, status)
                VALUES (?, ?, ?, ?, 'Club Secretary', ?, 'Active')
            """, (uname, sec_pw, full_name, email, cid))
            new_sec_id = cursor.lastrowid
            cursor.execute("INSERT OR IGNORE INTO authority_club_assignments (admin_id, club_id, role, is_primary) VALUES (?, ?, 'Secretary', 1)", (new_sec_id, cid))
            cursor.execute(
                "INSERT OR IGNORE INTO secretary_club_assignments (secretary_id, club_id) VALUES (?, ?)",
                (new_sec_id, cid)
            )
            cursor.execute(
                "UPDATE clubs SET secretary_id = COALESCE(secretary_id, ?) WHERE id = ?",
                (new_sec_id, cid)
            )

        # 3. Club President
        has_pres = cursor.execute("""
            SELECT a.id FROM admins a
            LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'President'
            WHERE a.status = 'Active'
              AND (aca.id IS NOT NULL OR (a.assigned_club_id = ? AND a.role IN ('Club President', 'President')))
            LIMIT 1
        """, (cid, cid)).fetchone()
        if not has_pres:
            base_pres = "president_cc" if cid in (1, 2) else f"pres_{slug}_{cid}"
            uname = _unique_username(base_pres)
            full_name = f"{stu_name} (President, {cname})" if stu_name and len(stu_name) > 2 else f"{cname} President"
            email = f"{uname}@vit.edu"
            cursor.execute("""
                INSERT INTO admins (username, password, full_name, email, role, assigned_club_id, status)
                VALUES (?, ?, ?, ?, 'Club President', ?, 'Active')
            """, (uname, pres_pw, full_name, email, cid))
            new_pid = cursor.lastrowid
            cursor.execute("INSERT OR IGNORE INTO authority_club_assignments (admin_id, club_id, role, is_primary) VALUES (?, ?, 'President', 1)", (new_pid, cid))

    conn.commit()


def resolve_application_approver(conn, club_id, applied_position, position_id=None):
    """Dynamically resolve (assigned_approver_id, approving_authority_role) using many-to-many club assignments."""
    pos_type = (applied_position or 'Volunteer').strip()
    authority_role = AUTHORITY_ROLE_MAP.get(pos_type, 'Coordinator')
    approver_id = None

    if authority_role == 'Coordinator':
        if position_id:
            row = conn.execute("""
                SELECT a.id
                FROM volunteer_positions vp
                JOIN admins a ON vp.coordinator_id = a.id
                WHERE vp.id = ? AND vp.club_id = ?
                  AND a.role IN ('Club Coordinator', 'Coordinator') AND a.status = 'Active'
                  AND (a.assigned_club_id = ? OR EXISTS (
                      SELECT 1 FROM authority_club_assignments aca
                      WHERE aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'Coordinator'
                  ))
                LIMIT 1
            """, (position_id, club_id, club_id, club_id)).fetchone()
            if row:
                approver_id = row[0]
        if not approver_id:
            row = conn.execute("""
                SELECT a.id FROM admins a
                LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'Coordinator'
                WHERE a.status = 'Active' AND a.role IN ('Club Coordinator', 'Coordinator')
                  AND (aca.id IS NOT NULL OR a.assigned_club_id = ?)
                ORDER BY CASE WHEN aca.id IS NOT NULL THEN 0 ELSE 1 END,
                         CASE WHEN a.role = 'Club Coordinator' THEN 0 ELSE 1 END,
                         a.id DESC
                LIMIT 1
            """, (club_id, club_id)).fetchone()
            if row:
                approver_id = row[0]
    elif authority_role == 'Secretary':
        row = conn.execute("""
            SELECT a.id FROM admins a
            LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'Secretary'
            WHERE a.status = 'Active' AND a.role IN ('Club Secretary', 'Secretary')
              AND (aca.id IS NOT NULL OR a.assigned_club_id = ? OR a.id IN (
                  SELECT secretary_id FROM secretary_club_assignments WHERE club_id = ?
              ))
            ORDER BY CASE WHEN aca.id IS NOT NULL THEN 0 ELSE 1 END, a.id ASC
            LIMIT 1
        """, (club_id, club_id, club_id)).fetchone()
        if row:
            approver_id = row[0]
    elif authority_role == 'President':
        row = conn.execute("""
            SELECT a.id FROM admins a
            LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'President'
            WHERE a.status = 'Active' AND a.role IN ('Club President', 'President')
              AND (aca.id IS NOT NULL OR a.assigned_club_id = ?)
            ORDER BY CASE WHEN aca.id IS NOT NULL THEN 0 ELSE 1 END, a.id ASC
            LIMIT 1
        """, (club_id, club_id)).fetchone()
        if row:
            approver_id = row[0]
    elif authority_role == 'Faculty Admin':
        row = conn.execute("""
            SELECT id FROM admins
            WHERE role IN ('Faculty Admin', 'Admin') AND status = 'Active'
            ORDER BY CASE WHEN role = 'Faculty Admin' THEN 0 ELSE 1 END, id ASC
            LIMIT 1
        """).fetchone()
        if row:
            approver_id = row[0]

    return approver_id, authority_role


def backfill_application_routing(conn):
    """Safely backfill missing approver/authority IDs without wiping legitimate multi-club secretary links."""
    cursor = conn.cursor()

    has_va = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='volunteer_applications'"
    ).fetchone()
    if not has_va:
        conn.commit()
        return

    has_notifs = bool(cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notifications'"
    ).fetchone())

    rows = cursor.execute("""
        SELECT id, club_id, position_id, coordinator_id, assigned_approver_id,
               applied_position, approving_authority_role, evaluated_by, evaluated_by_id, evaluated_at,
               student_id, application_code, status
        FROM volunteer_applications
    """).fetchall()

    for r in rows:
        pos_type = (r[5] or 'Volunteer').strip()
        expected_auth = AUTHORITY_ROLE_MAP.get(pos_type, 'Coordinator')
        auth_role = (r[6] or '').strip() or expected_auth
        was_missing_approver = (r[4] is None)
        approver_id = r[4]
        coord_id = r[3]
        eval_by = r[7]
        eval_by_id = r[8]

        # Match evaluated_by full_name -> evaluated_by_id if missing
        if eval_by and not eval_by_id:
            adm = cursor.execute(
                "SELECT id FROM admins WHERE full_name = ? LIMIT 1", (str(eval_by),)
            ).fetchone()
            if adm:
                eval_by_id = adm[0]

        if approver_id:
            st_chk = cursor.execute("SELECT status FROM admins WHERE id = ?", (approver_id,)).fetchone()
            if not st_chk or st_chk[0] != 'Active':
                approver_id = None
                coord_id = None

        if not approver_id:
            if pos_type in ('Volunteer', 'Club Volunteer') and eval_by_id:
                adm_chk = cursor.execute("""
                    SELECT a.id FROM admins a
                    LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'Coordinator'
                    WHERE a.id = ? AND a.role IN ('Club Coordinator', 'Coordinator') AND a.status = 'Active'
                      AND (aca.id IS NOT NULL OR a.assigned_club_id = ?)
                """, (r[1], eval_by_id, r[1])).fetchone()
                if adm_chk:
                    approver_id = adm_chk[0]
            if not approver_id and pos_type in ('Volunteer', 'Club Volunteer') and coord_id:
                adm_chk = cursor.execute("""
                    SELECT a.id FROM admins a
                    LEFT JOIN authority_club_assignments aca ON aca.admin_id = a.id AND aca.club_id = ? AND aca.role = 'Coordinator'
                    WHERE a.id = ? AND a.role IN ('Club Coordinator', 'Coordinator') AND a.status = 'Active'
                      AND (aca.id IS NOT NULL OR a.assigned_club_id = ?)
                """, (r[1], coord_id, r[1])).fetchone()
                if adm_chk:
                    approver_id = adm_chk[0]
            if not approver_id:
                approver_id, _ = resolve_application_approver(conn, r[1], pos_type, r[2])

        if pos_type in ('Volunteer', 'Club Volunteer') and not coord_id and approver_id:
            coord_id = approver_id

        cursor.execute("""
            UPDATE volunteer_applications
            SET approving_authority_role = ?,
                coordinator_id = ?,
                assigned_approver_id = ?,
                evaluated_by_id = COALESCE(evaluated_by_id, ?),
                decision_timestamp = COALESCE(decision_timestamp, evaluated_at)
            WHERE id = ?
        """, (auth_role, coord_id, approver_id, eval_by_id, r[0]))

        if was_missing_approver and approver_id and has_notifs and (r[12] or '') in ('Pending', 'Submitted', 'Under Review'):
            app_code = r[11] or f"APP-{r[0]}"
            st_row = cursor.execute("SELECT name FROM students WHERE id = ?", (r[10],)).fetchone()
            cl_row = cursor.execute("SELECT name FROM clubs WHERE id = ?", (r[1],)).fetchone()
            st_name = st_row[0] if st_row else 'Student'
            cl_name = cl_row[0] if cl_row else f"Club #{r[1]}"
            link_map = {
                'Coordinator': f"/coordinator/applications/{r[0]}",
                'Secretary': '/secretary/applications',
                'President': '/president/secretary-applications',
                'Faculty Admin': '/admin/presidents',
            }
            target_link = link_map.get(auth_role, '/unified-login')
            exists_notif = cursor.execute(
                "SELECT 1 FROM notifications WHERE admin_id = ? AND club_id = ? AND message LIKE ?",
                (approver_id, r[1], f"%{app_code}%")
            ).fetchone()
            if not exists_notif:
                cursor.execute("""
                    INSERT INTO notifications (admin_id, club_id, title, message, type, link)
                    VALUES (?, ?, ?, ?, 'info', ?)
                """, (approver_id, r[1], f"New {pos_type} Application",
                      f"{st_name} applied for {pos_type} ({app_code}) in {cl_name}.", target_link))

    conn.commit()

def seed_accounts(conn):
    cursor = conn.cursor()
    # Admin
    cursor.execute("SELECT id FROM admins WHERE username = ?", ('admin',))
    if not cursor.fetchone():
        admin_pass = generate_password_hash('admin123')
        cursor.execute('''
            INSERT INTO admins (username, password, full_name, email, role, status)
            VALUES (?, ?, ?, ?, ?, 'Active')
        ''', ('admin', admin_pass, 'Dean of Student Affairs', 'admin@vit.edu', 'Faculty Admin'))

    # Faculty Admin secondary demo
    cursor.execute("SELECT id FROM admins WHERE username = ?", ('faculty_admin',))
    if not cursor.fetchone():
        fac_pass = generate_password_hash('faculty123')
        cursor.execute('''
            INSERT INTO admins (username, password, full_name, email, role, status)
            VALUES (?, ?, ?, ?, ?, 'Active')
        ''', ('faculty_admin', fac_pass, 'Dr. Rajesh Sharma (Dean / Faculty Admin)', 'dean.admin@vit.edu', 'Faculty Admin'))
    
    # Coordinator
    cursor.execute("SELECT id FROM admins WHERE username = ?", ('coord_tech',))
    if not cursor.fetchone():
        coord_pass = generate_password_hash('coord123')
        cursor.execute('''
            INSERT INTO admins (username, password, full_name, email, role, assigned_club_id, status)
            VALUES (?, ?, ?, ?, ?, ?, 'Active')
        ''', ('coord_tech', coord_pass, 'Prof. Neha Gupta (Coding Club Coordinator)', 'coord.coding@vit.edu', 'Club Coordinator', 2))

    # Coding Club student coordinator
    cursor.execute("SELECT id FROM admins WHERE username = ?", ('coord_cc',))
    if not cursor.fetchone():
        coord_pass = generate_password_hash('coord123')
        cursor.execute('''
            INSERT INTO admins (username, password, full_name, email, role, assigned_club_id, status)
            VALUES (?, ?, ?, ?, ?, ?, 'Active')
        ''', ('coord_cc', coord_pass, 'Priya Joshi (Coordinator, Coding Club)', 'coord.coding@vit.edu', 'Club Coordinator', 2))
    conn.commit()

def seed_vit_clubs(conn):
    """Seeds verified VIT Pune clubs categorized into the 5 official domains."""
    cursor = conn.cursor()

    clubs = [
        # CATEGORY 1: Technical
        {
            "name": "TRF (Technical Research Forum)",
            "category": "Technical",
            "club_type": "Chapter",
            "description": "Premier student research forum at VIT Pune dedicated to high-impact IEEE journal publications, national patents, robotics prototypes, embedded IoT, and signal processing innovations.",
            "objectives": "Foster academic and industrial research, guide students in IEEE paper publication, and prototype novel patentable tech.",
            "activities": "Weekly research paper reading seminars, patent drafting workshops, hardware prototyping marathons, ROS2 masterclasses.",
            "skills_required": "C++, Python, Machine Learning, Embedded Systems, Circuit Design, Analytical Writing",
            "eligibility": "All B.Tech years (FY, SY, TY, Final Year) with passion for research & innovation.",
            "faculty_coordinator": "Dr. Sanjay Bhosale (EnTC Dept)",
            "student_coordinator": "Varun Deshpande (BE EnTC)",
            "faculty_phone": "+91 98234 11224",
            "student_phone": "+91 91234 98702",
            "email": "trf@vit.edu",
            "instagram_url": "https://instagram.com/trf_vit",
            "icon": "fa-microscope",
            "image_url": "https://images.unsplash.com/photo-1507668077129-56e32842fceb?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0a2540 0%, #1e3a8a 100%)",
            "verification_status": "Verified Active",
            "established_year": "2018"
        },
        {
            "name": "Coding Club VIT Pune",
            "category": "Technical",
            "club_type": "Club",
            "description": "The flagship competitive coding and software development community of VIT Pune. Organizes algorithmic contests, ICPC prep, and full-stack web/app dev bootcamps.",
            "objectives": "Elevate programming culture, build open-source products, and prepare students for ICPC & top product tech companies.",
            "activities": "Weekly CodeSprint contests on LeetCode/Codeforces, Web3 bootcamps, annual 36-hour HackInfinity national hackathon.",
            "skills_required": "Data Structures & Algorithms, C++, Java, Python, Web/App Development, Git",
            "eligibility": "All branches and years eligible. Basic logic and enthusiasm required.",
            "faculty_coordinator": "Prof. Neha Gupta (Comp Dept)",
            "student_coordinator": "Rohan Kulkarni (TE Computer)",
            "faculty_phone": "+91 98765 43211",
            "student_phone": "+91 91234 56781",
            "email": "coders@vit.edu",
            "instagram_url": "https://instagram.com/codingclub_vit",
            "icon": "fa-code",
            "image_url": "https://images.unsplash.com/photo-1555066931-4365d14bab8c?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e3a8a 0%, #3b82f6 100%)",
            "verification_status": "Verified Active",
            "established_year": "2017"
        },
        {
            "name": "Microsoft Learn Student Club (MLSC)",
            "category": "Technical",
            "club_type": "Chapter",
            "description": "Official Microsoft student ambassador chapter at VIT Pune, conducting Azure Cloud bootcamps, AI workshops, Imagine Cup guidance, and global developer fests.",
            "objectives": "Empower students with Microsoft Cloud & AI toolchains and connect them to global student developer opportunities.",
            "activities": "Azure AI fundamentals, DevOps masterclasses, GitHub workshops, Microsoft Imagine Cup hackathons.",
            "skills_required": "Cloud Computing, Python, C#, Azure, Web Development",
            "eligibility": "Open to all engineering students passionate about cloud and AI.",
            "faculty_coordinator": "Dr. Anand Kulkarni (IT Dept)",
            "student_coordinator": "Ishaan Roy (TE IT)",
            "faculty_phone": "+91 98234 11223",
            "student_phone": "+91 91234 98701",
            "email": "mlsc@vit.edu",
            "instagram_url": "https://instagram.com/mlsc_vitpune",
            "icon": "fa-brands fa-microsoft",
            "image_url": "https://images.unsplash.com/photo-1517245386807-bb43f82c33c4?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0284c7 0%, #0369a1 100%)",
            "verification_status": "Verified Active",
            "established_year": "2021"
        },
        {
            "name": "CSI VIT Pune & Team Griffin",
            "category": "Technical",
            "club_type": "Team",
            "description": "The Computer Society of India student branch at VIT Pune and Team Griffin India, winning national robotics and cyber defense competitions.",
            "objectives": "Cultivate high-end cybersecurity, system design, and competitive software engineering skills.",
            "activities": "CTF cyber security challenges, system architecture hackathons, open source contributions.",
            "skills_required": "Cybersecurity, Linux, Networking, Backend Architecture, Python/Go",
            "eligibility": "Students with an inquisitive mind in security, networking, or systems.",
            "faculty_coordinator": "Prof. Smita Jadhav (Comp Dept)",
            "student_coordinator": "Siddharth Nair (BE Computer)",
            "faculty_phone": "+91 98234 11227",
            "student_phone": "+91 91234 98705",
            "email": "csi.griffin@vit.edu",
            "instagram_url": "https://instagram.com/csi_vitpune",
            "icon": "fa-shield-halved",
            "image_url": "https://images.unsplash.com/photo-1526374965328-7f61d4dc18c5?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0f172a 0%, #0369a1 100%)",
            "verification_status": "Verified Active",
            "established_year": "2015"
        },
        {
            "name": "Veloce Racing Club",
            "category": "Technical",
            "club_type": "Team",
            "description": "Official Formula Student and SAE collegiate team designing, fabricating, and racing combustion and electric formula-style single-seater prototype cars.",
            "objectives": "Design, engineer, fabricate, and test world-class FSAE race cars for national & international formula student races.",
            "activities": "CAD modeling, FEA structural analysis, chassis welding, telemetry testing, dynamic track trials.",
            "skills_required": "SolidWorks, CATIA, ANSYS, Vehicle Dynamics, Electrical Powertrains, Welding",
            "eligibility": "Mechanical, Electrical, EnTC, Instrumentation and Computer students.",
            "faculty_coordinator": "Dr. Milind Joshi (Automobile & Mech Dept)",
            "student_coordinator": "Sanket Sawant (BE Mechanical)",
            "faculty_phone": "+91 98234 11228",
            "student_phone": "+91 91234 98706",
            "email": "veloce@vit.edu",
            "instagram_url": "https://instagram.com/teamveloce_vit",
            "icon": "fa-car-side",
            "image_url": "https://images.unsplash.com/photo-1568605117036-5fe5e7bab0b7?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e1b4b 0%, #1e40af 100%)",
            "verification_status": "Verified Active",
            "established_year": "2016"
        },
        {
            "name": "Catalyst Game Development",
            "category": "Technical",
            "club_type": "Club",
            "description": "Game development and interactive multimedia lab fostering indie game creation using Unreal Engine, Unity, 3D modeling in Blender, and gameplay design.",
            "objectives": "Build cutting-edge 2D/3D games, VR experiences, and participate in Global Game Jam.",
            "activities": "48-hour game jams, Blender 3D modeling workshops, shader programming, game narrative design.",
            "skills_required": "Unity, Unreal Engine, C#, C++, Blender, 3D Animation, Sound Design",
            "eligibility": "Students passionate about digital art, gameplay mechanics, and programming.",
            "faculty_coordinator": "Prof. Gaurav Patil (AI&DS Dept)",
            "student_coordinator": "Pranav Joshi (TE AI&DS)",
            "faculty_phone": "+91 98234 11229",
            "student_phone": "+91 91234 98707",
            "email": "catalyst@vit.edu",
            "instagram_url": "https://instagram.com/catalyst_vit",
            "icon": "fa-gamepad",
            "image_url": "https://images.unsplash.com/photo-1550745165-9bc0b252726f?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e3a8a 0%, #60a5fa 100%)",
            "verification_status": "Verified Active",
            "established_year": "2020"
        },
        {
            "name": "Reality Spectra Team",
            "category": "Technical",
            "club_type": "Team",
            "description": "AR/VR and Spatial Computing collective building immersive Metaverse experiences, Apple Vision Pro concepts, and industrial digital twins.",
            "objectives": "Pioneer spatial computing and immersive augmented reality software on campus.",
            "activities": "Meta Quest VR development, ARKit/ARCore workshops, spatial audio synthesis.",
            "skills_required": "Unity, ARKit, ARCore, C#, ShaderLab, 3D Rigging",
            "eligibility": "All branches with an interest in XR (Extended Reality).",
            "faculty_coordinator": "Dr. Chetan More (Robotics Dept)",
            "student_coordinator": "Atharva Kadam (TE EnTC)",
            "faculty_phone": "+91 98234 11230",
            "student_phone": "+91 91234 98708",
            "email": "realityspectra@vit.edu",
            "instagram_url": "https://instagram.com/realityspectra_vit",
            "icon": "fa-vr-cardboard",
            "image_url": "https://images.unsplash.com/photo-1592478411213-6153e4ebc07d?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0c4a6e 0%, #0284c7 100%)",
            "verification_status": "Verified Active",
            "established_year": "2022"
        },
        {
            "name": "Robotics & Automation Society",
            "category": "Technical",
            "club_type": "Club",
            "description": "Flagship robotics guild of VIT Pune participating in international Robocon competitions, building combat bots, quadcopters, and industrial automation arms.",
            "objectives": "Excel in ABU Robocon, build autonomous indoor navigation robots, and foster mechanical-electrical integration.",
            "activities": "RoboWars battle bot builds, ROS navigation sprints, PCB etching and microcontroller bootcamps.",
            "skills_required": "Embedded C, Microcontrollers, CAD, ROS, Motor Drivers, Power Electronics",
            "eligibility": "Open to all engineering students.",
            "faculty_coordinator": "Prof. A. K. Sen",
            "student_coordinator": "Siddharth Roy (TE)",
            "faculty_phone": "+91 98888 11111",
            "student_phone": "+91 97777 22222",
            "email": "robotics@vit.edu",
            "instagram_url": "https://instagram.com/robotics_vit",
            "icon": "fa-robot",
            "image_url": "https://images.unsplash.com/photo-1485827404703-89b55fcc595e?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #172554 0%, #2563eb 100%)",
            "verification_status": "Verified Active",
            "established_year": "2018"
        },

        # CATEGORY 2: Cultural, Arts, Literature & Media
        {
            "name": "Cultural Club VIT Pune",
            "category": "Cultural, Arts, Literature & Media",
            "club_type": "Club",
            "description": "The soul of campus celebrations, street plays (Nukkad Natak), inter-collegiate annual festivals, literary debates, poetry slams, and traditional day extravaganzas.",
            "objectives": "Promote artistic heritage, cultural unity, dramatic flair, and stage presence across Maharashtra.",
            "activities": "Purushottam Karandak rehearsals, Firodiya Karandak theater prep, street play awareness tours.",
            "skills_required": "Acting, Scriptwriting, Direction, Stage Management, Public Speaking",
            "eligibility": "Passionate creative students from any academic year.",
            "faculty_coordinator": "Prof. Sunita Deshmukh (Applied Sci)",
            "student_coordinator": "Sneha Mehta (TE IT)",
            "faculty_phone": "+91 98765 43213",
            "student_phone": "+91 91234 56783",
            "email": "cultural@vit.edu",
            "instagram_url": "https://instagram.com/cultural_vit",
            "icon": "fa-masks-theater",
            "image_url": "https://images.unsplash.com/photo-1514525253161-7a46d19cd819?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e3a8a 0%, #38bdf8 100%)",
            "verification_status": "Verified Active",
            "established_year": "2016"
        },
        {
            "name": "Dance Club VIT Pune",
            "category": "Cultural, Arts, Literature & Media",
            "club_type": "Club",
            "description": "Expressing energy, rhythm and cinematic movement across Classical Kathak, Bharatanatyam, Hip-Hop, Popping, Krump, and Bollywood fusion styles.",
            "objectives": "Represent VIT Pune at Mood Indigo, Malhar, and national collegiate choreography competitions.",
            "activities": "Daily choreography sessions, dance battles, annual Mega Showcase at Amphitheatre.",
            "skills_required": "Rhythm, Stage Energy, Flexibility, Discipline, Choreography skills",
            "eligibility": "All interested dancers from beginner to professional.",
            "faculty_coordinator": "Prof. Ananya Roy (Mechanical Dept)",
            "student_coordinator": "Kartik Nair (TE Mechanical)",
            "faculty_phone": "+91 98765 43214",
            "student_phone": "+91 91234 56784",
            "email": "dance@vit.edu",
            "instagram_url": "https://instagram.com/danceclub_vit",
            "icon": "fa-person-walking",
            "image_url": "https://images.unsplash.com/photo-1547153760-18fc86324498?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1d4ed8 0%, #60a5fa 100%)",
            "verification_status": "Verified Active",
            "established_year": "2019"
        },
        {
            "name": "Music Club VIT Pune",
            "category": "Cultural, Arts, Literature & Media",
            "club_type": "Club",
            "description": "Uniting classical vocalists, rock vocalists, electric guitarists, keyboardists, drummers, sound engineers, and Indian classical percussionists.",
            "objectives": "Perform in campus acoustic nights, battle of bands, and produce original campus music tracks.",
            "activities": "Weekly acoustic jam sessions, multi-track audio mixing workshops, band showdowns.",
            "skills_required": "Vocal training, Guitar, Keyboard, Drums, Tabla, Audio Production (DAW)",
            "eligibility": "Musicians and sound enthusiasts across all college branches.",
            "faculty_coordinator": "Prof. Arvind Rao (Electrical Dept)",
            "student_coordinator": "Aditi Sen (BE Electrical)",
            "faculty_phone": "+91 98765 43215",
            "student_phone": "+91 91234 56785",
            "email": "music@vit.edu",
            "instagram_url": "https://instagram.com/musicclub_vit",
            "icon": "fa-guitar",
            "image_url": "https://images.unsplash.com/photo-1511671782779-c97d3d27a1d4?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0f172a 0%, #2563eb 100%)",
            "verification_status": "Verified Active",
            "established_year": "2018"
        },
        {
            "name": "Photography & Media Club",
            "category": "Cultural, Arts, Literature & Media",
            "club_type": "Club",
            "description": "Documenting campus life through visual storytelling, short filmmaking, DSLR photography, drone videography, and color grading masterclasses.",
            "objectives": "Capture official college events, create documentary shorts, and nurture student cinematographers.",
            "activities": "Photo walks in Pune heritage spots, lighting masterclasses, event red-carpet coverage, YouTube reels.",
            "skills_required": "Camera operation, Lightroom, Premiere Pro, After Effects, Composition",
            "eligibility": "Students with passion for visual arts. Owning a DSLR is NOT mandatory.",
            "faculty_coordinator": "Prof. Manoj Tiwari (Civil Dept)",
            "student_coordinator": "Tanvi Kadam (TE Electronics)",
            "faculty_phone": "+91 98765 43217",
            "student_phone": "+91 91234 56787",
            "email": "shutterbugs@vit.edu",
            "instagram_url": "https://instagram.com/photoclub_vit",
            "icon": "fa-camera",
            "image_url": "https://images.unsplash.com/photo-1516035069371-29a1b244cc32?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e3a8a 0%, #0ea5e9 100%)",
            "verification_status": "Verified Active",
            "established_year": "2019"
        },
        {
            "name": "Vishwa Conclave",
            "category": "Cultural, Arts, Literature & Media",
            "club_type": "Initiative",
            "description": "Flagship national youth conclave and intellectual forum welcoming diplomats, visionary leaders, literary stalwarts, and youth icons to VIT Pune.",
            "objectives": "Ignite impactful youth dialogues, public diplomacy debates, and high-level panel conferences.",
            "activities": "Annual 2-day Vishwa Conclave summit, guest keynote lectures, Model United Nations (MUN).",
            "skills_required": "Public Speaking, Diplomatic Protocol, Event Anchoring, Corporate PR",
            "eligibility": "Articulate, motivated students across all branches.",
            "faculty_coordinator": "Dr. Suhasini Kulkarni (Humanities Dept)",
            "student_coordinator": "Tanvi Deshmukh (BE Computer)",
            "faculty_phone": "+91 98234 11232",
            "student_phone": "+91 91234 98710",
            "email": "vishwaconclave@vit.edu",
            "instagram_url": "https://instagram.com/vishwaconclave",
            "icon": "fa-landmark",
            "image_url": "https://images.unsplash.com/photo-1492684223066-81342ee5ff30?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e293b 0%, #2563eb 100%)",
            "verification_status": "Verified Active",
            "established_year": "2018"
        },

        # CATEGORY 3: Social Service & Community Development
        {
            "name": "NSS VIT Pune (National Service Scheme)",
            "category": "Social Service & Community Development",
            "club_type": "Chapter",
            "description": "Leading community empowerment wing organizing blood donation drives, rural village digital literacy camps, tree plantation initiatives, and health checkup camps.",
            "objectives": "Inculcate social responsibility, civic ethics, and empathy in engineering graduates through grassroots village service.",
            "activities": "Annual 7-day Special Rural Camp in adopted villages, mega blood donation camps, river cleanup drives.",
            "skills_required": "Volunteering spirit, Empathy, Leadership, Community Organization, First Aid",
            "eligibility": "All students committed to 120 hours of annual selfless community service.",
            "faculty_coordinator": "Prof. S. R. Patil (NSS Program Officer)",
            "student_coordinator": "Omkar Deshmukh (TE Mechanical)",
            "faculty_phone": "+91 98221 44556",
            "student_phone": "+91 91456 77889",
            "email": "nss@vit.edu",
            "instagram_url": "https://instagram.com/nss_vitpune",
            "icon": "fa-hands-holding-child",
            "image_url": "https://images.unsplash.com/photo-1593113598332-cd288d649433?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0f172a 0%, #1e40af 100%)",
            "verification_status": "Verified Active",
            "established_year": "2014"
        },
        {
            "name": "Rotaract Club of VIT Pune",
            "category": "Social Service & Community Development",
            "club_type": "Club",
            "description": "Youth wing of Rotary International driving impactful city-wide social projects, environmental preservation drives, animal welfare shelters, and youth leadership.",
            "objectives": "Develop leadership and professional integrity while addressing urgent humanitarian issues in Pune city.",
            "activities": "Project Umeed education kits distribution, cyber safety awareness for school children, street dog vaccination drives.",
            "skills_required": "Project Management, Public Relations, Empathy, Fund Raising, Graphic Design",
            "eligibility": "Undergraduate engineering students eager to make societal impact.",
            "faculty_coordinator": "Prof. Meera Kulkarni (IT Dept)",
            "student_coordinator": "Shreya Shinde (TE EnTC)",
            "faculty_phone": "+91 98223 88990",
            "student_phone": "+91 91567 44321",
            "email": "rotaract@vit.edu",
            "instagram_url": "https://instagram.com/rc_vitpune",
            "icon": "fa-hand-holding-heart",
            "image_url": "https://images.unsplash.com/photo-1469571486292-0ba58a3f068b?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e3a8a 0%, #0284c7 100%)",
            "verification_status": "Verified Active",
            "established_year": "2016"
        },
        {
            "name": "Social Welfare & Eco Cell",
            "category": "Social Service & Community Development",
            "club_type": "Committee",
            "description": "Student-led green sustainable campus advocacy team conducting zero-waste audits, e-waste recycling collection, and organic campus composting.",
            "objectives": "Transform VIT Pune into a carbon-neutral, zero-plastic sustainable green engineering institution.",
            "activities": "Solar energy audits, plastic-free campus campaigns, botanical garden biodiversity tracking.",
            "skills_required": "Environmental Science, Research, Data Analysis, Campaigning",
            "eligibility": "All environmentally conscious engineers.",
            "faculty_coordinator": "Dr. Aparna Patil (Civil & Environmental)",
            "student_coordinator": "Gaurav Joshi (BE Civil)",
            "faculty_phone": "+91 98901 22334",
            "student_phone": "+91 91234 55667",
            "email": "ecocell@vit.edu",
            "instagram_url": "https://instagram.com/ecocell_vit",
            "icon": "fa-leaf",
            "image_url": "https://images.unsplash.com/photo-1542601906990-b4d3fb778b09?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0284c7 0%, #0369a1 100%)",
            "verification_status": "Verified Active",
            "established_year": "2019"
        },

        # CATEGORY 4: Self-development, Career & Professional Skills
        {
            "name": "VEDC (VIT Entrepreneurship Development Cell)",
            "category": "Self-development, Career & Professional Skills",
            "club_type": "Committee",
            "description": "Nurturing student startup founders through incubator support, venture capital pitching, angel investor mentor hours, and annual E-Summit.",
            "objectives": "Ignite startup mindset, teach business model canvas, and facilitate seed angel funding for student startups.",
            "activities": "Shark Tank Campus Edition, Founder Fireside Chats, Pitch Deck Competitions, IP & Patent Clinics.",
            "skills_required": "Business Strategy, Financial Modeling, Pitching, Product Management, Marketing",
            "eligibility": "Students with startup ideas or aspiring to enter product management & venture capital.",
            "faculty_coordinator": "Prof. Meenakshi Sundaram (MBA/Comp Dept)",
            "student_coordinator": "Devang Mehta (TE Comp)",
            "faculty_phone": "+91 98234 11226",
            "student_phone": "+91 91234 98704",
            "email": "vedc@vit.edu",
            "instagram_url": "https://instagram.com/vedc_vit",
            "icon": "fa-rocket",
            "image_url": "https://images.unsplash.com/photo-1559136555-9303baea8ebd?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%)",
            "verification_status": "Verified Active",
            "established_year": "2017"
        },
        {
            "name": "Indus Connect",
            "category": "Self-development, Career & Professional Skills",
            "club_type": "Initiative",
            "description": "Strategic corporate bridge connecting engineering scholars with industry alumni, CXOs, mock placement interviewers, and leadership masterclasses.",
            "objectives": "Accelerate placement readiness, corporate soft skills, resume building, and international alumni mentorship.",
            "activities": "Alumni Mock Technical Interviews, Resume Roast Sessions, Salary Negotiation & HR Seminars.",
            "skills_required": "Communication, Networking, Professional Etiquette, LinkedIn Optimization",
            "eligibility": "Second, Third, and Final Year students preparing for internships and placements.",
            "faculty_coordinator": "Prof. Deepak Mahajan (Dean Career Services)",
            "student_coordinator": "Ritu Agarwal (BE IT)",
            "faculty_phone": "+91 98234 11235",
            "student_phone": "+91 91234 98713",
            "email": "indusconnect@vit.edu",
            "instagram_url": "https://instagram.com/indusconnect_vit",
            "icon": "fa-handshake-angle",
            "image_url": "https://images.unsplash.com/photo-1521737604893-d14cc237f11d?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0c4a6e 0%, #0284c7 100%)",
            "verification_status": "Verified Active",
            "established_year": "2019"
        },
        {
            "name": "InnovSphere",
            "category": "Self-development, Career & Professional Skills",
            "club_type": "Club",
            "description": "Interdisciplinary ideation and soft skills incubator honing design thinking, parliamentary debate acumen, public speaking, and impactful leadership.",
            "objectives": "Transform introverted engineering minds into charismatic communicators and empathetic team leaders.",
            "activities": "Toastmasters style impromptu speeches, Case Study Competitions, Design Thinking sprints.",
            "skills_required": "Critical Thinking, Public Speaking, Group Discussion, Negotiation",
            "eligibility": "Open to all students looking to boost stage presence and self-confidence.",
            "faculty_coordinator": "Dr. Aparna Kulkarni (Student Development)",
            "student_coordinator": "Aditya Sharma (TE Computer)",
            "faculty_phone": "+91 98234 11236",
            "student_phone": "+91 91234 98714",
            "email": "innovsphere@vit.edu",
            "instagram_url": "https://instagram.com/innovsphere_vit",
            "icon": "fa-lightbulb",
            "image_url": "https://images.unsplash.com/photo-1531482615713-2afd69097998?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e3a8a 0%, #3b82f6 100%)",
            "verification_status": "Verified Active",
            "established_year": "2022"
        },
        {
            "name": "EPEC (Event Planning & Execution Committee)",
            "category": "Self-development, Career & Professional Skills",
            "club_type": "Committee",
            "description": "Central event management engine of VIT Pune responsible for backstage logistics, sound/light coordination, hospitality, and VIP protocol for major summits.",
            "objectives": "Master mega-event coordination, emergency planning, budget management, and operational leadership.",
            "activities": "Organizing college convocations, celebrity night security setups, international conference staging.",
            "skills_required": "Logistics, Crisis Management, Time Management, Team Coordination",
            "eligibility": "High energy, hardworking students ready to coordinate on-ground operations.",
            "faculty_coordinator": "Prof. Radhika Shinde (Mechanical Dept)",
            "student_coordinator": "Nikhil Shinde (BE Mech)",
            "faculty_phone": "+91 98234 11225",
            "student_phone": "+91 91234 98703",
            "email": "epec@vit.edu",
            "instagram_url": "https://instagram.com/epec_vit",
            "icon": "fa-calendar-check",
            "image_url": "https://images.unsplash.com/photo-1511578314322-379afb476865?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e293b 0%, #1e40af 100%)",
            "verification_status": "Verified Active",
            "established_year": "2019"
        },

        # CATEGORY 5: Sports & Outdoor Activities
        {
            "name": "Sports Club VIT Pune",
            "category": "Sports & Outdoor Activities",
            "club_type": "Club",
            "description": "Nurturing collegiate athleticism in football, cricket, basketball, volleyball, table tennis, badminton, and representing VIT in inter-university tournaments.",
            "objectives": "Promote fitness, competitive sportsmanship, mental tenacity, and win prestigious Zonal & State trophies.",
            "activities": "Annual Inter-Department Vishwakarandak Sports Trophy, morning conditioning, university trials.",
            "skills_required": "Athletic fitness, Game tactics, Team synergy, Sports discipline",
            "eligibility": "All students interested in field and court athletics.",
            "faculty_coordinator": "Coach R. S. Bhardwaj (Sports Director)",
            "student_coordinator": "Vivek Chawla (BE Civil)",
            "faculty_phone": "+91 98765 43216",
            "student_phone": "+91 91234 56786",
            "email": "sports@vit.edu",
            "instagram_url": "https://instagram.com/sports_vit",
            "icon": "fa-volleyball",
            "image_url": "https://images.unsplash.com/photo-1461896836934-ffe607ba8211?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0f172a 0%, #2563eb 100%)",
            "verification_status": "Verified Active",
            "established_year": "2015"
        },
        {
            "name": "Chess Club VIT Pune",
            "category": "Sports & Outdoor Activities",
            "club_type": "Club",
            "description": "Fostering grandmaster calculations, rapid chess rating leagues, tactical puzzle tournaments, and collegiate chess olympiads.",
            "objectives": "Elevate FIDE ratings of campus players, analyze historic grandmaster games, and win inter-collegiate chess meets.",
            "activities": "Weekly 3+2 Blitz tournaments, Blindfold chess exhibitions, Swiss league championships.",
            "skills_required": "Tactical vision, Strategic patience, Positional play, Clock management",
            "eligibility": "Open to all chess enthusiasts from novice to rated grandmasters.",
            "faculty_coordinator": "Coach Ramesh Patil (Physical Education)",
            "student_coordinator": "Yashwant Singh (TE Civil)",
            "faculty_phone": "+91 98234 11233",
            "student_phone": "+91 91234 98711",
            "email": "chess@vit.edu",
            "instagram_url": "https://instagram.com/chess_vit",
            "icon": "fa-chess",
            "image_url": "https://images.unsplash.com/photo-1529699211952-734e80c4d42b?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e293b 0%, #475569 100%)",
            "verification_status": "Verified Active",
            "established_year": "2019"
        },
        {
            "name": "Fitness & Calisthenics Club",
            "category": "Sports & Outdoor Activities",
            "club_type": "Activity",
            "description": "Promoting functional gymnastics, pull-up endurance, bodybuilding fundamentals, high-intensity interval training (HIIT), and campus wellness.",
            "objectives": "Empower engineers with functional physical strength, mental resilience, and healthy lifestyle habits.",
            "activities": "Campus pull-up showdowns, CrossFit circuit bootcamps, sports nutrition seminars.",
            "skills_required": "Bodyweight control, Discipline, Endurance, Workout safety",
            "eligibility": "Every student passionate about staying fit and active.",
            "faculty_coordinator": "Coach Sunita Mane (Campus Gym)",
            "student_coordinator": "Omkar Patil (TE Mech)",
            "faculty_phone": "+91 98234 11234",
            "student_phone": "+91 91234 98712",
            "email": "fitness@vit.edu",
            "instagram_url": "https://instagram.com/fitness_vit",
            "icon": "fa-dumbbell",
            "image_url": "https://images.unsplash.com/photo-1534438327276-14e5300c3a48?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #1e3a8a 0%, #38bdf8 100%)",
            "verification_status": "Verified Active",
            "established_year": "2020"
        },
        {
            "name": "Trekking & Mountaineering Club",
            "category": "Sports & Outdoor Activities",
            "club_type": "Club",
            "description": "Exploring Sahyadri fort trails, rock climbing, high-altitude rappelling, wilderness survival camps, and ecological trail restoration.",
            "objectives": "Instill courage, outdoor endurance, conservation ethics, and celebrate Maharashtra's historic fort heritage.",
            "activities": "Rajgad night treks, Harishchandragad monsoon trails, Valley crossing & rope rescue drills.",
            "skills_required": "Trek endurance, Navigation, First aid, Leave No Trace ethics",
            "eligibility": "All adventurous students ready for outdoor expeditions.",
            "faculty_coordinator": "Prof. D. K. Shinde (Civil Dept)",
            "student_coordinator": "Pratik More (BE EnTC)",
            "faculty_phone": "+91 98229 11223",
            "student_phone": "+91 91334 88776",
            "email": "treks@vit.edu",
            "instagram_url": "https://instagram.com/trekkers_vit",
            "icon": "fa-mountain-sun",
            "image_url": "https://images.unsplash.com/photo-1464822759023-fed622ff2c3b?auto=format&fit=crop&w=800&q=80",
            "banner_gradient": "linear-gradient(135deg, #0f172a 0%, #0369a1 100%)",
            "verification_status": "Verified Active",
            "established_year": "2017"
        }
    ]

    for club in clubs:
        # Check if exists by name
        cursor.execute("SELECT id FROM clubs WHERE name = ?", (club['name'],))
        row = cursor.fetchone()
        if row:
            # Update missing attributes
            cursor.execute('''
                UPDATE clubs SET
                    category = ?, club_type = ?, description = ?, objectives = ?, activities = ?,
                    skills_required = ?, eligibility = ?, faculty_coordinator = ?, faculty_phone = ?,
                    student_coordinator = ?, student_phone = ?, email = ?, instagram_url = ?,
                    verification_status = ?, icon = ?, image_url = ?, banner_gradient = ?
                WHERE id = ?
            ''', (
                club['category'], club['club_type'], club['description'], club['objectives'], club['activities'],
                club['skills_required'], club['eligibility'], club['faculty_coordinator'], club['faculty_phone'],
                club['student_coordinator'], club['student_phone'], club['email'], club['instagram_url'],
                club['verification_status'], club['icon'], club['image_url'], club['banner_gradient'],
                row['id']
            ))
        else:
            cursor.execute('''
                INSERT INTO clubs (
                    name, category, club_type, description, objectives, activities,
                    skills_required, eligibility, faculty_coordinator, faculty_phone,
                    student_coordinator, student_phone, email, instagram_url,
                    verification_status, meeting_schedule, icon, image_url, banner_gradient, established_year
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                club['name'], club['category'], club['club_type'], club['description'], club['objectives'], club['activities'],
                club['skills_required'], club['eligibility'], club['faculty_coordinator'], club['faculty_phone'],
                club['student_coordinator'], club['student_phone'], club['email'], club['instagram_url'],
                club['verification_status'], "Every Wednesday, 4:30 PM", club['icon'], club['image_url'], club['banner_gradient'], club['established_year']
            ))
    conn.commit()

def seed_events(conn):
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) as count FROM events")
    if cursor.fetchone()['count'] <= 1:
        events = [
            (
                2, # Coding Club
                "HackInfinity 2026: 36-Hour National Hackathon",
                "2026-12-15",
                "09:00 AM - Next Day 05:00 PM",
                "Central Computing Complex & Labs",
                "Build scalable AI, Web3, FinTech and Smart City prototypes. Mentorship from Google & Microsoft engineers. Cash pool ₹1,00,000!",
                "Dr. Neha Gupta & Microsoft Mentors",
                "fa-laptop-code",
                250,
                "TOKEN-HACKINF-2026"
            ),
            (
                1, # TRF
                "IEEE Research Paper Drafting & Patent Workshop",
                "2026-12-05",
                "02:00 PM - 05:30 PM",
                "Auditorium 2 & R&D Cell",
                "Hands-on masterclass on structuring IEEE conference manuscripts, LaTeX styling, citations, and patent filing requirements.",
                "Dr. Sanjay Bhosale & Senior Researchers",
                "fa-microscope",
                120,
                "TOKEN-TRF-IEEE-2026"
            ),
            (
                9, # Cultural Club
                "Aura 2026: Annual Inter-College Cultural Extravaganza",
                "2026-12-22",
                "05:00 PM - 10:00 PM",
                "Main Amphitheatre",
                "Celebrity artist performances, street plays, classical solo battles, and inter-collegiate drama competitions.",
                "Cultural Council & Celebrity Guests",
                "fa-masks-theater",
                600,
                "TOKEN-AURA-2026"
            ),
            (
                14, # VEDC
                "E-Summit '26: Shark Tank Campus Edition",
                "2026-12-18",
                "11:00 AM - 04:00 PM",
                "Executive Seminar Hall",
                "Pitch early-stage prototypes directly to angel syndicates and venture capitalists for seed grant funding up to ₹5,00,000.",
                "Prominent TiE Pune Angel Investors",
                "fa-rocket",
                150,
                "TOKEN-ESUMMIT-2026"
            )
        ]
        cursor.executemany('''
            INSERT INTO events (club_id, title, date, time, venue, description, speaker, banner_icon, capacity, qr_code_token)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', events)
        conn.commit()

def seed_students_and_apps(conn):
    cursor = conn.cursor()
    # Check student with roll_no or email
    cursor.execute("SELECT id FROM students WHERE roll_no = ? OR email = ?", ('PRN2024CS1092', 'aarav.sharma@vit.edu'))
    student = cursor.fetchone()
    if not student:
        student_pass = generate_password_hash('student123')
        cursor.execute('''
            INSERT INTO students (name, email, password, roll_no, department, year, phone, skills, interests)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            'Aarav Sharma',
            'aarav.sharma@vit.edu',
            student_pass,
            'PRN2024CS1092',
            'Computer Engineering',
            'Third Year',
            '+91 98200 12345',
            'Python, React, Discrete Math, Machine Learning, C++',
            'Competitive Coding, Robotics, Open Source Research, Chess'
        ))
        conn.commit()
        s_id = cursor.lastrowid
    else:
        s_id = student['id']
        cursor.execute('''
            UPDATE students SET
                skills = COALESCE(skills, 'Python, React, Discrete Math, Machine Learning, C++'),
                interests = COALESCE(interests, 'Competitive Coding, Robotics, Open Source Research, Chess')
            WHERE id = ?
        ''', (s_id,))
        conn.commit()

    # Ensure Aarav has applications across varied statuses for demo realism
    # Coding Club (Selected -> Has Digital Club ID)
    cursor.execute("SELECT id FROM club_registrations WHERE student_id = ? AND club_id = ?", (s_id, 2))
    if not cursor.fetchone():
        cursor.execute('''
            INSERT INTO club_registrations (
                student_id, club_id, status, skills, interests, test_score, interview_score,
                coordinator_remarks, membership_number, membership_role, digital_card_activated
            ) VALUES (?, 2, 'Selected', 'Python, C++, Algorithms', 'Competitive Coding', 94.5, 96.0,
                     'Exceptional algorithmic knowledge and problem solving.', 'VIT-CC-2026-042', 'Core Technical Lead', 1)
        ''', (s_id,))

    # TRF (Interview Scheduled)
    cursor.execute("SELECT id FROM club_registrations WHERE student_id = ? AND club_id = ?", (s_id, 1))
    if not cursor.fetchone():
        cursor.execute('''
            INSERT INTO club_registrations (
                student_id, club_id, status, skills, interests, interview_date, interview_time, interview_venue, interview_notes
            ) VALUES (?, 1, 'Interview Scheduled', 'Machine Learning, LaTeX, Signal Processing', 'Research', '2026-12-04', '04:30 PM', 'R&D Cell Lab 4', 'Bring your manuscript draft and laptop')
        ''', (s_id,))

    # Cultural Club (Submitted)
    cursor.execute("SELECT id FROM club_registrations WHERE student_id = ? AND club_id = ?", (s_id, 9))
    if not cursor.fetchone():
        cursor.execute('''
            INSERT INTO club_registrations (
                student_id, club_id, status, skills, interests
            ) VALUES (?, 9, 'Submitted', 'Scriptwriting, Public Speaking', 'Drama and Stage Plays')
        ''', (s_id,))

    conn.commit()

if __name__ == '__main__':
    init_db()
    print("VIT Pune Database upgraded and initialized successfully.")
