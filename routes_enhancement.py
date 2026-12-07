
# =============================================================
# VIT PUNE ENHANCED MODULES & MASTER REQUIREMENTS
# =============================================================

# --- PART 1 & 2: VIT MAIN DESKTOP DASHBOARD ---
@app.route('/dashboard')
def vit_dashboard():
    """VIT Pune Desktop-first Unified Master Dashboard."""
    conn = get_db_connection()
    user_name = session.get('student_name') or session.get('admin_name') or 'Aarav Sharma'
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
@student_required
def student_applications():
    student_id = session.get('student_id')
    conn = get_db_connection()
    applications = conn.execute("""
        SELECT r.*, c.name as club_name, c.category as club_category, c.icon as club_icon,
               c.faculty_coordinator, c.student_coordinator
        FROM club_registrations r
        JOIN clubs c ON r.club_id = c.id
        WHERE r.student_id = ?
        ORDER BY r.registered_at DESC
    """, (student_id,)).fetchall()
    conn.close()
    return render_template('student_applications.html', applications=applications)


@app.route('/student/profile', methods=['GET', 'POST'])
@student_required
def student_profile():
    student_id = session.get('student_id')
    conn = get_db_connection()
    if request.method == 'POST':
        name = request.form.get('name')
        department = request.form.get('department')
        year = request.form.get('year')
        phone = request.form.get('phone')
        skills = request.form.get('skills')
        interests = request.form.get('interests')
        resume_url = request.form.get('resume_url')
        profile_picture = request.form.get('profile_picture')

        conn.execute("""
            UPDATE students SET
                name = ?, department = ?, year = ?, phone = ?,
                skills = ?, interests = ?, resume_url = ?, profile_picture = ?
            WHERE id = ?
        """, (name, department, year, phone, skills, interests, resume_url, profile_picture, student_id))
        conn.commit()
        session['student_name'] = name
        flash('Profile updated successfully!', 'success')
        conn.close()
        return redirect(url_for('student_profile'))

    student = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
    conn.close()
    return render_template('student_profile.html', student=student)


# --- PART 5: CLUB COORDINATOR MODULE ---
@app.route('/coordinator/dashboard')
def coordinator_dashboard():
    # Allow coordinator or admin
    if 'admin_id' not in session:
        flash('Please sign in with coordinator credentials.', 'warning')
        return redirect(url_for('admin_login'))
    
    conn = get_db_connection()
    admin_id = session['admin_id']
    admin = conn.execute("SELECT * FROM admins WHERE id = ?", (admin_id,)).fetchone()
    
    assigned_club_id = admin['assigned_club_id'] if admin else None
    
    if assigned_club_id:
        clubs = conn.execute("SELECT * FROM clubs WHERE id = ?", (assigned_club_id,)).fetchall()
        applications = conn.execute("""
            SELECT r.*, s.name as student_name, s.roll_no, s.email, s.department, s.year, c.name as club_name
            FROM club_registrations r
            JOIN students s ON r.student_id = s.id
            JOIN clubs c ON r.club_id = c.id
            WHERE r.club_id = ?
            ORDER BY r.registered_at DESC
        """, (assigned_club_id,)).fetchall()
        events = conn.execute("SELECT * FROM events WHERE club_id = ?", (assigned_club_id,)).fetchall()
    else:
        clubs = conn.execute("SELECT * FROM clubs ORDER BY name ASC").fetchall()
        applications = conn.execute("""
            SELECT r.*, s.name as student_name, s.roll_no, s.email, s.department, s.year, c.name as club_name
            FROM club_registrations r
            JOIN students s ON r.student_id = s.id
            JOIN clubs c ON r.club_id = c.id
            ORDER BY r.registered_at DESC
            LIMIT 50
        """).fetchall()
        events = conn.execute("SELECT * FROM events ORDER BY date ASC").fetchall()

    conn.close()
    return render_template('coordinator_dashboard.html', admin=admin, clubs=clubs, applications=applications, events=events)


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
    student_id = session.get('student_id') or 1
    conn = get_db_connection()
    notifs = conn.execute("SELECT * FROM notifications WHERE student_id = ? ORDER BY created_at DESC", (student_id,)).fetchall()
    conn.execute("UPDATE notifications SET is_read = 1 WHERE student_id = ?", (student_id,))
    conn.commit()
    conn.close()
    return render_template('notifications.html', notifications=notifs)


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


# --- PART 11: DISCRETE MATHEMATICS CONCEPTS (6 INTERACTIVE SECTIONS) ---
@app.route('/discrete-mathematics')
def discrete_mathematics():
    """Interactive Discrete Mathematics concepts connected to live database entities."""
    conn = get_db_connection()

    # 1. SET THEORY
    students_list = conn.execute("SELECT id, name, roll_no, department FROM students LIMIT 20").fetchall()
    clubs_list = conn.execute("SELECT id, name, category FROM clubs").fetchall()
    tech_clubs = [c for c in clubs_list if c['category'] == 'Technical']
    cultural_clubs = [c for c in clubs_list if 'Cultural' in c['category']]
    applied_students = conn.execute("""
        SELECT DISTINCT s.id, s.name, s.roll_no
        FROM students s
        JOIN club_registrations r ON s.id = r.student_id
    """).fetchall()
    selected_students = conn.execute("""
        SELECT DISTINCT s.id, s.name, s.roll_no
        FROM students s
        JOIN club_registrations r ON s.id = r.student_id
        WHERE r.status IN ('Selected', 'Approved')
    """).fetchall()

    # 2. RELATIONS: R ⊆ S × C
    relations = conn.execute("""
        SELECT r.id as rel_id, s.name as student_name, s.roll_no, c.name as club_name, r.status
        FROM club_registrations r
        JOIN students s ON r.student_id = s.id
        JOIN clubs c ON r.club_id = c.id
        LIMIT 15
    """).fetchall()

    # 3. FUNCTIONS: f: Application ID -> Current Status
    functions = conn.execute("""
        SELECT r.id as app_id, s.name as student_name, c.name as club_name, r.status
        FROM club_registrations r
        JOIN students s ON r.student_id = s.id
        JOIN clubs c ON r.club_id = c.id
        LIMIT 12
    """).fetchall()

    # 4. GRAPH THEORY: Bipartite Graph G = (V, E)
    graph_edges = conn.execute("""
        SELECT s.name as student_name, c.name as club_name, r.status
        FROM club_registrations r
        JOIN students s ON r.student_id = s.id
        JOIN clubs c ON r.club_id = c.id
        LIMIT 18
    """).fetchall()

    conn.close()
    return render_template('discrete_math.html',
                           students=students_list,
                           clubs=clubs_list,
                           tech_clubs=tech_clubs,
                           cultural_clubs=cultural_clubs,
                           applied_students=applied_students,
                           selected_students=selected_students,
                           relations=relations,
                           functions=functions,
                           graph_edges=graph_edges)
