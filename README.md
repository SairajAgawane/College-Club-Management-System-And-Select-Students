<<<<<<< HEAD
# College Club Management System

A modern, responsive, and full-featured web application designed for engineering colleges to manage student clubs, registrations, member directories, and campus events.

Built with **Python Flask**, **SQLite**, and modern **CSS Glassmorphism** styled in dark navy, purple, and blue gradient aesthetics.

---

## Key Features

### 1. Modern & Premium UI
- **Dark Navy, Purple, and Blue gradient theme** with glassmorphism cards and neon glow accents.
- **Font Awesome 6 icons** throughout headers, metric chips, tables, and actions.
- Fully responsive across desktop, laptop, tablet, and mobile browsers with collapsible mobile navigation.

### 2. Home Page
- Dynamic hero section with title, value proposition, and quick CTAs.
- Animated live metrics (Active Clubs, Enrolled Students, Live Events).
- Featured Clubs display with quick join shortcuts.
- Upcoming Events preview cards.

### 3. Explore Clubs & Details
- Complete directory of 9 engineering college clubs:
  1. **Technical Club**
  2. **Coding Club**
  3. **AI & ML Club**
  4. **Cultural Club**
  5. **Dance Club**
  6. **Music Club**
  7. **Sports Club**
  8. **Photography Club**
  9. **Entrepreneurship Club**
- Search by keyword and filter by category (Technology, Coding, Arts, Sports, etc.).
- Dedicated Club Details page featuring faculty coordinator, student lead, meeting schedule, member counts, and organized workshops.

### 4. Student Registration & Authentication
- Comprehensive registration form:
  - Student Name
  - College Email ID
  - Password
  - PRN / Roll Number
  - Department (Computer, IT, AI&DS, EnTC, Mechanical, Civil, Electrical, etc.)
  - Academic Year (FE, SE, TE, BE)
  - Target Club
  - Mobile Phone Number
- Persistent database storage in SQLite.
- Student login via Email or Roll Number.

### 5. Events Section
- Browse upcoming workshops, hackathons, and tournaments.
- Displays Event Name, Host Club, Date, Time, Venue, Description, Guest Speakers, and Live Seat Bookings.
- Instant 1-click student registration for events with seat capacity limits.

### 6. Student Dashboard
- Personal profile card displaying PRN, department, and verified contact info.
- Tabbed view of:
  - **Enrolled Clubs** with status badges and option to leave/switch clubs.
  - **Registered Events** with confirmed entry passes.
  - **Academic Profile Record**.

### 7. Central Admin Dashboard
- **Admin Authentication** with session security.
- **Metric Analytics**: Total clubs, registered students, events, and active memberships.
- **Student Database**: Search and filter students by keyword, department, or enrolled club.
- **Club Management (CRUD)**: Create new clubs, edit coordinator details and schedules, or delete clubs.
- **Event Management (CRUD)**: Schedule new competitions, edit dates/venues/capacities, or delete events.
- **Membership Status Control**: Approve, set pending, or reject student club applications.

---

## Technology Stack

- **Backend**: Python 3.x, Flask
- **Database**: SQLite3
- **Frontend**: HTML5, Modern CSS3 (Glassmorphism, Flexbox, CSS Grid), Vanilla JavaScript ES6
- **Icons**: Font Awesome 6
- **Testing**: Python `unittest` suite

---

## Project Structure

```text
college_club_system/
│
├── app.py                     # Main Flask web application & routing
├── test_system.py             # Automated unit tests covering all features
├── requirements.txt           # Python dependencies
├── README.md                  # Installation and documentation
│
├── database/
│   ├── db.py                  # Database connection, schema creation & seed data
│   └── club_system.db         # Persistent SQLite database file
│
├── static/
│   ├── css/
│   │   └── style.css          # Dark Navy/Purple theme, Glassmorphism, animations
│   └── js/
│       └── main.js            # Tabs, modal handlers, mobile nav, counter animations
│
└── templates/
    ├── base.html              # Base layout with navbar, alerts, and footer
    ├── index.html             # Homepage with hero, stats, featured clubs & events
    ├── clubs.html             # All clubs catalog with search & filter
    ├── club_details.html      # Individual club page with coordinators & events
    ├── events.html            # Events calendar and registration
    ├── register.html          # Student club registration form
    ├── login.html             # Student sign in page
    ├── student_dashboard.html # Student portal with memberships and passes
    └── admin/
        ├── login.html         # Administrator login portal
        └── dashboard.html     # Admin console with CRUD modals & student search
```

---

## Installation & Running Instructions

### 1. Prerequisites
Ensure you have Python 3.10 or higher installed. Check with:
```bash
python --version
```

### 2. Navigate to Project Folder
```bash
cd college_club_system
```

### 3. Install Dependencies
```bash
pip install -r requirements.txt
```

### 4. Initialize Database
Initialize the SQLite schema and seed the initial sample clubs, events, and demo accounts:
```bash
python database/db.py
```

### 5. Start the Application
Run the Flask server:
```bash
python app.py
```
Open your browser and navigate to:
**[http://127.0.0.1:5000](http://127.0.0.1:5000)**

---

## Default Login Credentials

### Administrator Portal
- **URL**: [http://127.0.0.1:5000/admin/login](http://127.0.0.1:5000/admin/login)
- **Username**: `admin`
- **Password**: `admin123`

### Demo Student Account
- **URL**: [http://127.0.0.1:5000/login](http://127.0.0.1:5000/login)
- **Email / PRN**: `student@enggcollege.edu` (or `PRN2024CS1092`)
- **Password**: `student123`

*(You can also register any new student directly via the `/register` form).*

---

## Running Automated Tests

To verify all endpoints, forms, student registrations, and admin CRUD actions:
```bash
python test_system.py
```
All 6 comprehensive test suites should pass with `OK`.
=======
# College-Club-Management-System-And-Select-Students
>>>>>>> edc034ebfc4134ab7e0e909e773109dabd5f4f25
