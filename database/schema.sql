CREATE TABLE IF NOT EXISTS admins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            full_name TEXT NOT NULL,
            email TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        , role TEXT DEFAULT 'Admin', assigned_club_id INTEGER, appointed_by INTEGER, status TEXT DEFAULT 'Active', student_id INTEGER, responsibility TEXT, recruitment_area TEXT, phone TEXT, department TEXT, academic_year TEXT, roll_no TEXT, profile_picture TEXT, appointed_at TIMESTAMP, last_login TIMESTAMP, designation TEXT, faculty_id TEXT);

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
        );

CREATE TABLE IF NOT EXISTS application_status_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id INTEGER NOT NULL,
            status TEXT NOT NULL,
            remarks TEXT,
            changed_by_role TEXT,
            changed_by_id INTEGER,
            changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(application_id) REFERENCES volunteer_applications(id)
        );

CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_name TEXT NOT NULL,
            actor_role TEXT NOT NULL,
            action TEXT NOT NULL,
            details TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        , user_id INTEGER, related_club_id INTEGER, previous_value TEXT, new_value TEXT);

CREATE TABLE IF NOT EXISTS "club_announcements" (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER,
            scope TEXT DEFAULT 'Club',
            target_club_id INTEGER,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            category TEXT DEFAULT 'General',
            attachment_name TEXT,
            attachment_path TEXT,
            publish_date TEXT,
            expiry_date TEXT,
            target_audience TEXT DEFAULT 'All Club Members',
            priority TEXT DEFAULT 'Normal',
            status TEXT DEFAULT 'Published',
            created_by_admin_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(club_id) REFERENCES clubs(id),
            FOREIGN KEY(created_by_admin_id) REFERENCES admins(id)
        );

CREATE TABLE IF NOT EXISTS club_meeting_attendance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id INTEGER NOT NULL,
            club_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            attendance_status TEXT DEFAULT 'Present',
            marked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            marked_by_secretary_id INTEGER,
            remarks TEXT,
            UNIQUE(meeting_id, student_id),
            FOREIGN KEY(meeting_id) REFERENCES club_meetings(id),
            FOREIGN KEY(student_id) REFERENCES students(id)
        );

CREATE TABLE IF NOT EXISTS club_meetings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL,
            meeting_title TEXT NOT NULL,
            meeting_date TEXT NOT NULL,
            start_time TEXT,
            end_time TEXT,
            venue TEXT,
            meeting_type TEXT DEFAULT 'Core Team',
            description TEXT,
            created_by_secretary_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(club_id) REFERENCES clubs(id)
        );

CREATE TABLE IF NOT EXISTS club_registration_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposed_club_name TEXT NOT NULL,
            category TEXT NOT NULL,
            description TEXT NOT NULL,
            proposed_faculty_incharge TEXT NOT NULL,
            faculty_email TEXT,
            proposed_president_name TEXT NOT NULL,
            applicant_student_id INTEGER,
            applicant_email TEXT,
            department TEXT,
            supporting_document TEXT,
            status TEXT DEFAULT 'Pending',
            review_notes TEXT,
            reviewed_by_admin_id INTEGER,
            reviewed_at TIMESTAMP,
            created_club_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, logo_path TEXT, objectives TEXT, activities TEXT, contact_details TEXT, president_admin_id INTEGER,
            FOREIGN KEY(applicant_student_id) REFERENCES students(id),
            FOREIGN KEY(reviewed_by_admin_id) REFERENCES admins(id),
            FOREIGN KEY(created_club_id) REFERENCES clubs(id)
        );

CREATE TABLE IF NOT EXISTS club_registrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            club_id INTEGER NOT NULL,
            status TEXT DEFAULT 'Approved',
            reason TEXT,
            registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, skills TEXT, interests TEXT, past_experience TEXT, interview_date TEXT, interview_time TEXT, interview_venue TEXT, interview_notes TEXT, portfolio_url TEXT, test_score REAL, interview_score REAL, coordinator_remarks TEXT, membership_number TEXT, membership_role TEXT DEFAULT 'Core Member', validity_period TEXT DEFAULT '2026-2027', digital_card_activated INTEGER DEFAULT 0,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (club_id) REFERENCES clubs(id) ON DELETE CASCADE,
            UNIQUE(student_id, club_id)
        );

CREATE TABLE IF NOT EXISTS club_volunteer_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL UNIQUE REFERENCES clubs(id),
            coordinator_id INTEGER REFERENCES admins(id),
            group_title TEXT,
            whatsapp_link TEXT,
            qr_code_path TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS clubs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            category TEXT NOT NULL,
            description TEXT NOT NULL,
            faculty_coordinator TEXT NOT NULL,
            faculty_phone TEXT,
            student_coordinator TEXT NOT NULL,
            student_phone TEXT,
            email TEXT,
            meeting_schedule TEXT,
            icon TEXT DEFAULT 'fa-users',
            image_url TEXT,
            banner_gradient TEXT,
            established_year TEXT DEFAULT '2020',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        , club_type TEXT DEFAULT 'Club', objectives TEXT, activities TEXT, skills_required TEXT, eligibility TEXT, instagram_url TEXT, verification_status TEXT DEFAULT 'Verified Active', meeting_location TEXT, contact_phone TEXT, approved_by INTEGER, faculty_record_id INTEGER, campus TEXT DEFAULT 'VIT Bibwewadi Campus', accepting_registrations INTEGER DEFAULT 1, logo_path TEXT, secretary_id INTEGER);

CREATE TABLE IF NOT EXISTS coordinator_applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            vacancy_id INTEGER NOT NULL REFERENCES coordinator_vacancies(id),
            club_id INTEGER NOT NULL REFERENCES clubs(id),
            student_id INTEGER REFERENCES students(id),
            applicant_name TEXT NOT NULL,
            applicant_email TEXT NOT NULL,
            prn_number TEXT,
            branch TEXT,
            year TEXT,
            phone TEXT,
            resume_path TEXT,
            experience TEXT,
            motivation TEXT,
            status TEXT DEFAULT 'Submitted',
            interview_date TEXT,
            interview_time TEXT,
            interview_mode TEXT DEFAULT 'Online',
            interview_link_or_venue TEXT,
            remarks TEXT,
            appointed_admin_id INTEGER REFERENCES admins(id),
            applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS coordinator_interview_slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL,
            coordinator_id INTEGER NOT NULL,
            position_id INTEGER,
            slot_date TEXT NOT NULL,
            slot_time TEXT NOT NULL,
            location TEXT NOT NULL,
            interview_mode TEXT DEFAULT 'Offline',
            meeting_link TEXT,
            instructions TEXT,
            additional_remarks TEXT,
            is_final_selected INTEGER DEFAULT 0,
            status TEXT DEFAULT 'Open',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(club_id) REFERENCES clubs(id),
            FOREIGN KEY(coordinator_id) REFERENCES admins(id)
        );

CREATE TABLE IF NOT EXISTS coordinator_vacancies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL REFERENCES clubs(id),
            created_by_secretary_id INTEGER REFERENCES admins(id),
            required_count INTEGER DEFAULT 1,
            role_title TEXT DEFAULT 'Club Coordinator',
            role_description TEXT,
            responsibilities TEXT,
            required_skills TEXT,
            eligibility TEXT,
            deadline TEXT,
            status TEXT DEFAULT 'Open',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS event_expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            item_name TEXT NOT NULL,
            quantity INTEGER DEFAULT 1,
            estimated_cost REAL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS event_registrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            event_id INTEGER NOT NULL,
            registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, attendance_status TEXT DEFAULT 'Registered', attendance_marked_at TIMESTAMP, feedback TEXT, rating INTEGER, status TEXT DEFAULT 'Confirmed', marked_by_secretary_id INTEGER, check_in_time TEXT,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,
            UNIQUE(student_id, event_id)
        );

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
            status TEXT DEFAULT 'Upcoming',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, qr_code_token TEXT, category TEXT DEFAULT 'Technical', start_time TEXT, end_time TEXT, registration_deadline TEXT, eligibility TEXT DEFAULT 'Open for All Students', instructions TEXT, poster_image TEXT, created_by_secretary_id INTEGER, president_approved INTEGER DEFAULT 1, president_notes TEXT, campus TEXT DEFAULT 'VIT Bibwewadi', volunteers_required INTEGER DEFAULT 10, volunteer_responsibilities TEXT, required_skills TEXT, expected_participants INTEGER DEFAULT 0, required_materials TEXT, food_budget REAL DEFAULT 0, decoration_budget REAL DEFAULT 0, technical_budget REAL DEFAULT 0, other_expenses REAL DEFAULT 0, total_estimated_cost REAL DEFAULT 0, approved_budget REAL DEFAULT 0, faculty_status TEXT DEFAULT 'Pending Faculty Approval', faculty_remarks TEXT, faculty_instructions TEXT, submitted_by_role TEXT, submitted_by_admin_id INTEGER, progress_report TEXT,
            FOREIGN KEY (club_id) REFERENCES clubs(id) ON DELETE CASCADE
        );

CREATE TABLE IF NOT EXISTS faculty_instructions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_admin_id INTEGER NOT NULL REFERENCES admins(id),
            target_club_id INTEGER REFERENCES clubs(id),
            target_role TEXT NOT NULL,
            title TEXT NOT NULL,
            instruction_text TEXT NOT NULL,
            status TEXT DEFAULT 'Sent',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS faculty_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            faculty_code TEXT UNIQUE NOT NULL,
            full_name TEXT NOT NULL,
            department TEXT NOT NULL,
            designation TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT,
            status TEXT DEFAULT 'Active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS interview_slot_votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slot_id INTEGER NOT NULL,
            application_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            club_id INTEGER NOT NULL,
            availability_status TEXT DEFAULT 'Available',
            is_preferred INTEGER DEFAULT 1,
            student_note TEXT,
            voted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(application_id),
            FOREIGN KEY(slot_id) REFERENCES coordinator_interview_slots(id),
            FOREIGN KEY(application_id) REFERENCES volunteer_applications(id),
            FOREIGN KEY(student_id) REFERENCES students(id)
        );

CREATE TABLE IF NOT EXISTS interview_slots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        club_id INTEGER NOT NULL,
        slot_date TEXT NOT NULL,
        slot_time TEXT NOT NULL,
        venue TEXT NOT NULL,
        capacity INTEGER DEFAULT 1,
        booked_by_student_id INTEGER,
        registration_id INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, start_time TEXT, end_time TEXT, time_interval TEXT DEFAULT '30 Mins', max_candidates INTEGER DEFAULT 1, interview_type TEXT DEFAULT 'Offline', meeting_link TEXT, instructions TEXT, status TEXT DEFAULT 'Available', created_by_secretary_id INTEGER, volunteer_app_id INTEGER,
        FOREIGN KEY (club_id) REFERENCES clubs(id) ON DELETE CASCADE,
        FOREIGN KEY (booked_by_student_id) REFERENCES students(id) ON DELETE SET NULL,
        FOREIGN KEY (registration_id) REFERENCES club_registrations(id) ON DELETE SET NULL
    );

CREATE TABLE IF NOT EXISTS leadership_appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL,
            admin_id INTEGER,
            student_id INTEGER,
            member_name TEXT NOT NULL,
            email TEXT,
            department TEXT,
            academic_year TEXT,
            roll_no TEXT,
            role TEXT NOT NULL,
            responsibility TEXT,
            recruitment_area TEXT,
            appointed_by INTEGER,
            appointed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            ended_at TIMESTAMP,
            status TEXT DEFAULT 'Active',
            notes TEXT,
            FOREIGN KEY(club_id) REFERENCES clubs(id),
            FOREIGN KEY(admin_id) REFERENCES admins(id),
            FOREIGN KEY(student_id) REFERENCES students(id)
        );

CREATE TABLE IF NOT EXISTS "messages" (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_admin_id INTEGER,
                sender_student_id INTEGER,
                sender_role TEXT NOT NULL,
                sender_name TEXT,
                receiver_admin_id INTEGER,
                receiver_student_id INTEGER,
                receiver_role TEXT NOT NULL,
                receiver_name TEXT,
                club_id INTEGER,
                subject TEXT NOT NULL,
                content TEXT NOT NULL,
                parent_message_id INTEGER,
                related_app_id INTEGER,
                is_read INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

CREATE TABLE IF NOT EXISTS notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            posted_by TEXT DEFAULT 'Admin',
            target_audience TEXT DEFAULT 'All',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS "notifications" (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER,
                admin_id INTEGER,
                club_id INTEGER,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                type TEXT DEFAULT 'info',
                is_read INTEGER DEFAULT 0,
                link TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

CREATE TABLE IF NOT EXISTS president_applications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        club_id INTEGER NOT NULL,
        candidate_name TEXT NOT NULL,
        candidate_prn TEXT NOT NULL,
        candidate_email TEXT NOT NULL,
        candidate_department TEXT NOT NULL,
        candidate_year TEXT NOT NULL,
        candidate_phone TEXT,
        vision_statement TEXT NOT NULL,
        past_leadership_experience TEXT,
        planned_club_initiatives TEXT,
        resume_filename TEXT,
        resume_path TEXT,
        status TEXT DEFAULT 'Under Review',
        interview_date TEXT,
        interview_time TEXT,
        interview_venue TEXT,
        meeting_link TEXT,
        faculty_instructions TEXT,
        interview_feedback TEXT,
        assigned_admin_username TEXT,
        applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (club_id) REFERENCES clubs(id) ON DELETE CASCADE
    );

CREATE TABLE IF NOT EXISTS president_instructions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            president_admin_id INTEGER NOT NULL REFERENCES admins(id),
            club_id INTEGER NOT NULL REFERENCES clubs(id),
            target_role TEXT NOT NULL,
            title TEXT NOT NULL,
            instructions TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS reports_issues (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_code TEXT,
            reported_by_admin_id INTEGER NOT NULL REFERENCES admins(id),
            reported_by_role TEXT NOT NULL,
            club_id INTEGER REFERENCES clubs(id),
            target_authority_role TEXT DEFAULT 'Faculty Admin',
            issue_category TEXT NOT NULL,
            subject TEXT NOT NULL,
            description TEXT NOT NULL,
            attachment_path TEXT,
            status TEXT DEFAULT 'Pending',
            admin_reply TEXT,
            admin_instructions TEXT,
            resolution_history TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS authority_club_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
            club_id INTEGER NOT NULL REFERENCES clubs(id) ON DELETE CASCADE,
            role TEXT NOT NULL,
            is_primary INTEGER DEFAULT 0,
            assigned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(admin_id, club_id, role)
        );

CREATE TABLE IF NOT EXISTS secretary_club_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            secretary_id INTEGER NOT NULL REFERENCES admins(id),
            club_id INTEGER NOT NULL REFERENCES clubs(id),
            assigned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(secretary_id, club_id)
        );

CREATE TABLE IF NOT EXISTS secretary_instructions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            secretary_id INTEGER NOT NULL REFERENCES admins(id),
            coordinator_id INTEGER NOT NULL REFERENCES admins(id),
            club_id INTEGER NOT NULL REFERENCES clubs(id),
            event_id INTEGER REFERENCES events(id),
            event_name TEXT,
            instructions TEXT NOT NULL,
            required_tasks TEXT,
            deadline TEXT,
            priority TEXT DEFAULT 'Medium',
            status TEXT DEFAULT 'Pending',
            coordinator_note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS student_resumes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            filename TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_size INTEGER,
            uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_primary INTEGER DEFAULT 1,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
        );

CREATE TABLE IF NOT EXISTS students (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            roll_no TEXT UNIQUE NOT NULL,
            department TEXT NOT NULL,
            year TEXT NOT NULL,
            phone TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        , skills TEXT, interests TEXT, profile_picture TEXT, resume_url TEXT, experience TEXT, achievements TEXT, bio TEXT, account_status TEXT DEFAULT 'Active', gender TEXT, dob TEXT, college_name TEXT DEFAULT 'Vishwakarma Institute of Technology, Pune', campus TEXT DEFAULT 'VIT Bibwewadi Campus', division TEXT DEFAULT 'A', class_roll_no TEXT, prev_club_experience TEXT, prev_volunteer_experience TEXT, prn_number TEXT, branch TEXT, resume_filename TEXT);

CREATE TABLE IF NOT EXISTS system_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL,
            category TEXT DEFAULT 'General',
            description TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_by INTEGER
        );

CREATE TABLE IF NOT EXISTS "volunteer_applications" (id INTEGER PRIMARY KEY AUTOINCREMENT, student_id INTEGER NOT NULL, club_id INTEGER NOT NULL, position_id INTEGER, coordinator_id INTEGER, assigned_approver_id INTEGER, status TEXT DEFAULT 'Submitted', cover_letter TEXT, resume_filename TEXT, resume_path TEXT, academic_year TEXT, department TEXT, skills TEXT, experience TEXT, interview_date TEXT, interview_start_time TEXT, interview_end_time TEXT, interview_venue TEXT, meeting_link TEXT, interview_instructions TEXT, interviewer_id INTEGER, interviewer_name TEXT, interview_remarks TEXT, interview_scheduled_at TIMESTAMP, interview_marks REAL, technical_marks REAL, communication_marks REAL, feedback TEXT, result_published_at TIMESTAMP, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, technical_test_marks REAL DEFAULT 0, aptitude_marks REAL DEFAULT 0, practical_test_marks REAL DEFAULT 0, test_total_marks REAL DEFAULT 0, tech_knowledge_marks REAL DEFAULT 0, problem_solving_marks REAL DEFAULT 0, leadership_marks REAL DEFAULT 0, interview_total_marks REAL DEFAULT 0, total_score REAL DEFAULT 0, strengths TEXT, improvements TEXT, recommendation TEXT, evaluated_by INTEGER, evaluated_by_id INTEGER, evaluated_at TIMESTAMP, decision_timestamp TIMESTAMP, final_selection_authority_id INTEGER, final_selection_authority TEXT, selection_date TIMESTAMP, final_remarks TEXT, digital_id_number TEXT, application_code TEXT, preferred_position TEXT, why_join_club TEXT, why_interested_position TEXT, prev_similar_experience TEXT, prev_club_participation TEXT, relevant_achievements TEXT, additional_info TEXT, willing_bibwewadi TEXT DEFAULT 'Yes', willing_kondhwa TEXT DEFAULT 'No', campus_priority TEXT DEFAULT 'Bibwewadi', comfortable_travel TEXT DEFAULT 'Yes', available_days TEXT, preferred_hours TEXT, weekly_availability TEXT, regular_meetings TEXT DEFAULT 'Yes', availability_notes TEXT, viewed_by_coordinator INTEGER DEFAULT 0, viewed_at TIMESTAMP, coordinator_remarks TEXT, interview_status TEXT DEFAULT 'Pending', final_slot_id INTEGER, why_select_you TEXT, interview_mode TEXT DEFAULT 'Online', prn_number TEXT, roll_number TEXT, branch TEXT, division TEXT, applicant_photo TEXT, event_id INTEGER, final_decision TEXT, applied_position TEXT DEFAULT 'Volunteer', approving_authority_role TEXT, student_year_normalized TEXT);

CREATE TABLE IF NOT EXISTS volunteer_duties (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL REFERENCES clubs(id),
            coordinator_id INTEGER NOT NULL REFERENCES admins(id),
            student_id INTEGER NOT NULL REFERENCES students(id),
            event_id INTEGER REFERENCES events(id),
            duty_title TEXT NOT NULL,
            instructions TEXT,
            participation_status TEXT DEFAULT 'Assigned',
            assigned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

CREATE TABLE IF NOT EXISTS volunteer_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL,
            coordinator_id INTEGER,
            title TEXT NOT NULL,
            department_target TEXT DEFAULT 'All Departments',
            vacancies INTEGER DEFAULT 5,
            responsibilities TEXT,
            skills_required TEXT,
            eligibility TEXT,
            deadline TEXT,
            status TEXT DEFAULT 'Open',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, president_notes TEXT, recruitment_title TEXT, members_required INTEGER DEFAULT 5, required_campus TEXT DEFAULT 'VIT Bibwewadi Campus', opening_date TEXT, additional_instructions TEXT, event_id INTEGER, created_by_secretary_id INTEGER, position_type TEXT DEFAULT 'Volunteer', published_by_admin_id INTEGER, published_by_role TEXT, approval_status TEXT DEFAULT 'Approved', forwarded_to_role TEXT, reviewed_by_admin_id INTEGER, review_notes TEXT, created_by_name TEXT, updated_at TIMESTAMP,
            FOREIGN KEY (club_id) REFERENCES clubs(id) ON DELETE CASCADE,
            FOREIGN KEY (coordinator_id) REFERENCES admins(id) ON DELETE SET NULL
        );
