import unittest
import time
from app import app
from database.db import init_db, get_db_connection

class CollegeClubSystemTestCase(unittest.TestCase):
    def setUp(self):
        app.config['TESTING'] = True
        app.config['WTF_CSRF_ENABLED'] = False
        self.client = app.test_client()
        init_db()

    def test_01_home_page(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"College Club Management System", response.data)
        self.assertIn(b"Technical Club", response.data)
        self.assertIn(b"Coding Club", response.data)

    def test_02_clubs_page(self):
        response = self.client.get('/clubs')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Coding Club", response.data)
        self.assertIn(b"Cultural Club", response.data)
        self.assertIn(b"AI &amp; ML Club", response.data)

    def test_03_club_details_page(self):
        response = self.client.get('/clubs/1')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Technical Club", response.data)
        self.assertIn(b"Faculty Coordinator", response.data)

    def test_04_events_page(self):
        response = self.client.get('/events')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"HackInfinity", response.data)
        self.assertIn(b"RoboWars", response.data)

    def test_05_student_registration_and_login(self):
        unique_suffix = str(int(time.time() * 1000))[-6:]
        email = f"pooja_{unique_suffix}@enggcollege.edu"
        roll_no = f"PRN{unique_suffix}"
        
        # Register new student
        reg_payload = {
            'name': 'Pooja Patil',
            'email': email,
            'password': 'password123',
            'roll_no': roll_no,
            'department': 'Computer Engineering',
            'year': 'Third Year (TE)',
            'phone': '+91 99999 88888',
            'club_id': 1 # Technical Club
        }
        res = self.client.post('/register', data=reg_payload, follow_redirects=True)
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"Pooja Patil", res.data)
        self.assertIn(b"Technical Club", res.data)

        # Logout
        res = self.client.get('/logout', follow_redirects=True)
        self.assertEqual(res.status_code, 200)

        # Log back in
        login_payload = {
            'identifier': email,
            'password': 'password123'
        }
        res = self.client.post('/login', data=login_payload, follow_redirects=True)
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"Pooja Patil", res.data)

    def test_06_admin_login_and_operations(self):
        unique_suffix = str(int(time.time() * 1000))[-6:]
        club_name = f"Robotics Society {unique_suffix}"

        # Login as Admin
        admin_payload = {
            'username': 'admin',
            'password': 'admin123'
        }
        res = self.client.post('/admin/login', data=admin_payload, follow_redirects=True)
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"Administrator Dashboard", res.data)

        # Add New Club
        new_club_payload = {
            'name': club_name,
            'category': 'Engineering & Robotics',
            'description': 'Advanced autonomous bots, ROS2, and drone tech.',
            'faculty_coordinator': 'Prof. A. K. Sen',
            'faculty_phone': '+91 98888 11111',
            'student_coordinator': 'Siddharth Roy (TE)',
            'student_phone': '+91 97777 22222',
            'email': 'robotics@enggcollege.edu',
            'meeting_schedule': 'Thursday 4 PM',
            'icon': 'fa-robot',
            'image_url': 'https://images.unsplash.com/photo-1485827404703-89b55fcc595e',
            'banner_gradient': 'linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%)',
            'established_year': '2024'
        }
        res = self.client.post('/admin/clubs/add', data=new_club_payload, follow_redirects=True)
        self.assertEqual(res.status_code, 200)
        self.assertIn(club_name.encode(), res.data)

        # Add New Event
        conn = get_db_connection()
        club = conn.execute("SELECT id FROM clubs WHERE name = ?", (club_name,)).fetchone()
        conn.close()

        new_event_payload = {
            'club_id': club['id'],
            'title': f'Autonomous Drone Workshop {unique_suffix}',
            'date': '2026-12-15',
            'time': '02:00 PM - 05:00 PM',
            'venue': 'Aero Hangar & Ground',
            'description': 'Hands-on PX4 autopilot setup and test flights.',
            'speaker': 'DroneTech Experts',
            'capacity': 50
        }
        res = self.client.post('/admin/events/add', data=new_event_payload, follow_redirects=True)
        self.assertEqual(res.status_code, 200)
        self.assertIn(f'Autonomous Drone Workshop {unique_suffix}'.encode(), res.data)


if __name__ == '__main__':
    unittest.main()
