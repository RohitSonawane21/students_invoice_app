"""
Student Invoice Web App (Flask + Oracle + ReportLab)
====================================================

This single file contains the *full working example* split into clearly marked sections:

- FILE: app.py                -> the main Flask application (Python)
- TEMPLATES (three files)     -> base.html, index.html, and a small partial for the invoice row
- STATIC (one file)           -> static/js/main.js (AJAX logic)
- README / Setup / DB DDL     -> instructions and example Oracle DDL to create the required tables & sequences

What this provides
-------------------
A minimal, clear, and extendable Flask application that:
1. Connects to an Oracle database using python-oracledb (with a Session Pool).
2. Renders a spreadsheet-like view where each row is a student and the columns are months.
3. Lets you mark a month's payment as "Paid" for a student; that action updates the database.
4. When a payment is marked paid the server:
   - creates an invoice record in the invoices table,
   - generates a PDF invoice using ReportLab and saves it to disk,
   - returns a link so the user can download the PDF or request to email it.

The file below is heavily commented. The comments explain *what* each function does *and why* we do it that way.

HOW TO USE
----------
1. Create a virtual environment: python -m venv venv && source venv/bin/activate
2. Install dependencies: pip install flask oracledb reportlab python-dotenv
   - `python-oracledb` is used to connect to Oracle.
   - `reportlab` is used to draw PDF invoices.
   - `python-dotenv` is optional but helpful for local env vars.
3. Create the Oracle schema (DDL included near the end of this document). Adapt names to your environment.
4. Create an `.env` file with DB credentials and SMTP config (sample shown below).
5. Start the app: export FLASK_APP=app.py; flask run --host=0.0.0.0 --port=5000

NOTE: This example focuses on clarity over production hardening. For production you should add
- Authentication & authorization,
- Input validation & stronger error handling,
- Proper file cleanup and virus scanning for generated files,
- HTTPS and secure SMTP connection configuration,
- Use a persistent object storage (S3, etc.) for PDFs if scaling.

===============================================================================
# ---------------------------
# FILE: app.py (Flask backend)
# ---------------------------
"""

# -------------------------------
# Imports and configuration
# -------------------------------
import os
import json
import re
from datetime import date, datetime
from pathlib import Path
from io import BytesIO

from flask import (
    Flask, render_template, request, jsonify, send_file, url_for, redirect
)

# Oracle DB driver
import oracledb

# ReportLab - used to draw the PDF invoice
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.lib.units import mm

# Email utilities for optional emailing of invoices
import smtplib
from email.message import EmailMessage

# Optional: load environment variables from a .env file in development
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    # python-dotenv is optional; if it's not available the code still works with env vars set by the user
    pass

# -------------------------------
# App config - read from environment variables for safety
# -------------------------------

DB_USER = os.getenv("DB_USER", "app_user")
DB_PASSWORD = os.getenv("DB_PASSWORD", "app_password")
# DB_DSN should be like host:port/service_name e.g. 127.0.0.1:1521/XEPDB1
DB_DSN = os.getenv("DB_DSN", "localhost:1521/XEPDB1")

# Where invoices will be written locally (ensure the directory exists and is writable by the app)
INVOICES_DIR = Path(os.getenv("INVOICES_DIR", "./invoices")).resolve()
INVOICES_DIR.mkdir(parents=True, exist_ok=True)

# SMTP config for sending emails (optional)
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.example.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
EMAIL_FROM = os.getenv("EMAIL_FROM", "invoices@example.com")

# Flask config
app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret-key")

# -------------------------------
# Oracle connection pooling
# -------------------------------
# Use python-oracledb's connection pool to efficiently manage DB connections in a web app.
# Pools let us reuse connections between requests instead of creating a fresh connection each time.

pool = None

try:
    # create_pool is a high-level helper; adjust min/max/increment to your workload
    pool = oracledb.create_pool(
        user=DB_USER,
        password=DB_PASSWORD,
        dsn=DB_DSN,
        min=1,
        max=4,
        increment=1,
        threaded=True,
        getmode=oracledb.POOL_GETMODE_WAIT,
    )
    print("Oracle connection pool created.")
except Exception as e:
    # If pool creation fails we'll fall back to single connections per request.
    pool = None
    print("Warning: Could not create Oracle pool - falling back to direct connections.")
    print(e)


def get_connection():
    """
    Acquire an Oracle connection.

    If a pool exists we acquire a connection from the pool (recommended in a web app).
    If pool creation failed we open a direct connection (less efficient).

    IMPORTANT: callers must close the connection when finished. When using a pool, calling
    conn.close() returns the connection to the pool.
    """
    if pool is not None:
        return pool.acquire()
    else:
        return oracledb.connect(user=DB_USER, password=DB_PASSWORD, dsn=DB_DSN)


# -------------------------------
# Helper functions: months and pivoting
# -------------------------------

def generate_month_list(n_months=12):
    """
    Generate a list of month keys in 'YYYY-MM' format for the most recent `n_months` months,
    ordered from oldest to newest.

    We use 'YYYY-MM' strings because they pivot nicely in templates and are easy to store in the DB.
    (Alternatively you could store first-of-month DATE values.)
    """
    months = []
    today = date.today().replace(day=1)  # normalize to start-of-month
    for i in range(n_months - 1, -1, -1):
        # subtract months by shifting year/month
        year = today.year
        month = today.month - i
        while month <= 0:
            month += 12
            year -= 1
        months.append(f"{year}-{month:02d}")
    return months


# -------------------------------
# Database access: fetch students + payments
# -------------------------------

def fetch_students_and_payments(months):
    """
    Returns a list of students, each with a `payments` dict mapping month->payment info.

    The idea: SQL pulls all students and all payments for the months of interest, and Python
    creates the pivot (table-like structure) for the front-end.

    months: list of 'YYYY-MM' strings
    """
    conn = None
    try:
        conn = get_connection()
        cur = conn.cursor()

        # Fetch basic student info
        cur.execute("""
            SELECT student_id, full_name, email, phone
            FROM students
            ORDER BY full_name
        """)
        students_raw = cur.fetchall()

        # Build a map student_id -> student dict
        students = {}
        for sid, full_name, email, phone in students_raw:
            students[sid] = {
                "student_id": sid,
                "full_name": full_name,
                "email": email,
                "phone": phone,
                "payments": {m: None for m in months},  # initialize with None
            }

        # Fetch payments for the months in question. We use BETWEEN on the string form.
        # Note: if you used DATE for payment_month adjust this query accordingly.
        start_month = months[0]
        end_month = months[-1]

        cur.execute(
            """
            SELECT student_id, payment_month, status, amount, invoice_id
            FROM payments
            WHERE payment_month BETWEEN :start_month AND :end_month
            """,
            start_month=start_month,
            end_month=end_month,
        )

        for student_id, payment_month, status, amount, invoice_id in cur.fetchall():
            if student_id in students:
                students[student_id]["payments"][payment_month] = {
                    "status": status,
                    "amount": float(amount) if amount is not None else None,
                    "invoice_id": invoice_id,
                }

        # Final result as list preserving original order
        result = [students[sid] for sid, *_ in students_raw]
        return result

    except Exception as e:
        print(f"Database error in fetch_students_and_payments: {e}")
        # Return empty list instead of crashing
        return []
    finally:
        # Always ensure the connection is closed/returned to the pool
        if conn:
            conn.close()


# -------------------------------
# Invoice PDF generation
# -------------------------------

def generate_invoice_pdf(invoice_id: int, invoice_number: str, student: dict, month: str, amount: float) -> Path:
    """
    Generate a simple invoice PDF using ReportLab and return the file path.

    invoice_id: DB id for the invoice (used to name the file)
    invoice_number: formatted invoice number string
    student: dict with student info (full_name, email, phone)
    month: payment month string 'YYYY-MM'
    amount: numeric amount

    The PDF is written under INVOICES_DIR/invoice_<invoice_id>.pdf
    """
    try:
        # Validate inputs
        if not isinstance(invoice_id, int) or invoice_id <= 0:
            raise ValueError("Invalid invoice_id")
        if not invoice_number or not isinstance(invoice_number, str):
            raise ValueError("Invalid invoice_number")
        if not student or not isinstance(student, dict):
            raise ValueError("Invalid student data")
        if not month or not isinstance(month, str):
            raise ValueError("Invalid month")
        if not isinstance(amount, (int, float)) or amount <= 0:
            raise ValueError("Invalid amount")

        # Ensure the invoices directory exists and is writable
        if not INVOICES_DIR.exists():
            INVOICES_DIR.mkdir(parents=True, exist_ok=True)
        
        if not os.access(INVOICES_DIR, os.W_OK):
            raise PermissionError(f"Cannot write to invoices directory: {INVOICES_DIR}")

        filename = INVOICES_DIR / f"invoice_{invoice_id}.pdf"
        
        # Check if file already exists and handle it
        if filename.exists():
            print(f"Warning: PDF file already exists, overwriting: {filename}")

        # Create a canvas with A4 size
        c = canvas.Canvas(str(filename), pagesize=A4)
        width, height = A4

        # Title
        c.setFont("Helvetica-Bold", 16)
        c.drawString(20 * mm, (height - 20 * mm), "Invoice")

        # Invoice meta
        c.setFont("Helvetica", 10)
        c.drawString(20 * mm, (height - 30 * mm), f"Invoice No: {invoice_number}")
        c.drawString(20 * mm, (height - 35 * mm), f"Date: {datetime.now().strftime('%Y-%m-%d')}")

        # Student info - handle None values gracefully
        c.drawString(20 * mm, (height - 45 * mm), f"Bill To: {student.get('full_name', 'N/A')}")
        c.drawString(20 * mm, (height - 50 * mm), f"Email: {student.get('email', 'N/A')}")
        c.drawString(20 * mm, (height - 55 * mm), f"Phone: {student.get('phone', 'N/A')}")

        # Line item header
        c.setFont("Helvetica-Bold", 11)
        c.drawString(20 * mm, (height - 70 * mm), "Description")
        c.drawString(140 * mm, (height - 70 * mm), "Amount")

        # Line item
        c.setFont("Helvetica", 11)
        c.drawString(20 * mm, (height - 80 * mm), f"Payment for month: {month}")
        c.drawRightString(200 * mm, (height - 80 * mm), f"{amount:.2f}")

        # Total
        c.setFont("Helvetica-Bold", 12)
        c.drawString(20 * mm, (height - 100 * mm), "Total")
        c.drawRightString(200 * mm, (height - 100 * mm), f"{amount:.2f}")

        # Footer note
        c.setFont("Helvetica", 9)
        c.drawString(20 * mm, 20 * mm, "Thank you for your payment.")

        c.showPage()
        c.save()

        # Verify the file was created successfully
        if not filename.exists():
            raise RuntimeError(f"PDF file was not created: {filename}")
        
        if filename.stat().st_size == 0:
            raise RuntimeError(f"PDF file is empty: {filename}")

        print(f"PDF generated successfully: {filename}")
        return filename

    except Exception as e:
        print(f"Error generating PDF for invoice {invoice_id}: {e}")
        # Clean up any partial file
        filename = INVOICES_DIR / f"invoice_{invoice_id}.pdf"
        if filename.exists():
            try:
                filename.unlink()
                print(f"Cleaned up partial PDF file: {filename}")
            except Exception as cleanup_error:
                print(f"Warning: Could not clean up partial file: {cleanup_error}")
        raise RuntimeError(f"Failed to generate PDF: {str(e)}")


# -------------------------------
# Create invoice in DB & PDF
# -------------------------------

def create_invoice_record_and_pdf(conn, student_id: int, student: dict, month: str, amount: float):
    """
    Create a new invoice record in the invoices table, generate the PDF file and return invoice_id and path.

    Steps:
    1. Obtain the next invoice_id from the sequence (SELECT invoices_seq.NEXTVAL FROM dual)
    2. Build an invoice number string
    3. Insert the invoice row (including the path where the PDF will be stored)
    4. Generate the PDF with ReportLab and save it

    This separation (DB record first, file second) ensures the invoice_id is available for naming and
    for referencing the file path in the DB row.
    """
    cur = conn.cursor()

    # 1) Get a new invoice id from the DB sequence (this is Oracle-specific and is common pattern)
    cur.execute("SELECT invoices_seq.NEXTVAL FROM dual")
    invoice_id = cur.fetchone()[0]

    # 2) Build invoice number (human-friendly)
    invoice_number = f"INV-{invoice_id:06d}"

    # 3) Determine PDF path
    pdf_path = str(INVOICES_DIR / f"invoice_{invoice_id}.pdf")

    # 4) Insert invoice row with the chosen invoice_id (we already got nextval so we can insert with it)
    cur.execute(
        """
        INSERT INTO invoices (invoice_id, student_id, invoice_number, amount, created_at, pdf_path)
        VALUES (:invoice_id, :student_id, :invoice_number, :amount, SYSTIMESTAMP, :pdf_path)
        """,
        invoice_id=invoice_id,
        student_id=student_id,
        invoice_number=invoice_number,
        amount=amount,
        pdf_path=pdf_path,
    )

    # commit so the invoice row exists (and the invoice_id is persisted)
    conn.commit()

    # 5) Generate the PDF using ReportLab
    generate_invoice_pdf(invoice_id, invoice_number, student, month, amount)

    # Return the invoice_id and filename
    return invoice_id, pdf_path


# -------------------------------
# Route: Home / index -> render the student-month table
# -------------------------------
@app.route("/", methods=["GET"])  # display the table
def index():
    """
    Render the main page. We generate the months list (last 12 months by default), load students and payments,
    and render the Jinja2 template. The template will draw a spreadsheet-style table.
    """
    months = generate_month_list(12)
    students = fetch_students_and_payments(months)

    # Render a template and pass months + students. We use Jinja2 to loop rows/columns.
    return render_template("index.html", months=months, students=students)


# -------------------------------
# Route: mark_paid -> AJAX endpoint to mark payment as paid, create invoice, and return invoice link
# -------------------------------
@app.route("/mark_paid", methods=["POST"])
def mark_paid():
    """
    AJAX endpoint called by the front-end when the user clicks `Mark Paid` for a student+month.

    Expected JSON body: { "student_id": 123, "month": "2025-09", "amount": 1000.0 }

    Behavior:
    - Upsert the payments row (insert if missing else update status to 'PAID')
    - Create an invoice record and PDF
    - Update the payments row with invoice_id
    - Return JSON with success and download URL for the PDF
    """
    try:
        payload = request.get_json()
        if not payload:
            return jsonify({"success": False, "error": "No JSON data provided"}), 400

        # Validate and extract inputs
        try:
            student_id = int(payload.get("student_id"))
        except (ValueError, TypeError):
            return jsonify({"success": False, "error": "Invalid student_id format"}), 400

        month = payload.get("month", "").strip()
        if not month or not isinstance(month, str):
            return jsonify({"success": False, "error": "Invalid month format"}), 400

        # Validate month format (YYYY-MM)
        if not re.match(r'^\d{4}-\d{2}$', month):
            return jsonify({"success": False, "error": "Month must be in YYYY-MM format"}), 400

        try:
            amount = float(payload.get("amount", 0.0))
        except (ValueError, TypeError):
            return jsonify({"success": False, "error": "Invalid amount format"}), 400

        if amount <= 0:
            return jsonify({"success": False, "error": "Amount must be greater than 0"}), 400

        if student_id <= 0:
            return jsonify({"success": False, "error": "Student ID must be positive"}), 400

    except Exception as e:
        return jsonify({"success": False, "error": f"Input validation error: {str(e)}"}), 400

    conn = None
    try:
        conn = get_connection()
        cur = conn.cursor()

        # First verify the student exists
        cur.execute("SELECT student_id FROM students WHERE student_id = :sid", sid=student_id)
        if not cur.fetchone():
            return jsonify({"success": False, "error": "Student not found"}), 404

        # Check whether a payment row exists for this student+month
        cur.execute(
            "SELECT payment_id, status, invoice_id FROM payments WHERE student_id = :sid AND payment_month = :mon",
            sid=student_id,
            mon=month,
        )
        row = cur.fetchone()

        if row:
            payment_id, status, existing_invoice_id = row
            # If already paid, just return existing invoice link (idempotent)
            if status == 'PAID' and existing_invoice_id is not None:
                download_url = url_for('download_invoice', invoice_id=existing_invoice_id)
                return jsonify({"success": True, "invoice_id": existing_invoice_id, "download_url": download_url})

            # Update the existing payment row
            cur.execute(
                "UPDATE payments SET status = 'PAID', amount = :amt, paid_at = SYSTIMESTAMP WHERE payment_id = :pid",
                amt=amount,
                pid=payment_id,
            )
            conn.commit()
        else:
            # Insert a new payment row. We assume payments_seq exists.
            cur.execute("SELECT payments_seq.NEXTVAL FROM dual")
            new_payment_id = cur.fetchone()[0]

            cur.execute(
                "INSERT INTO payments (payment_id, student_id, payment_month, status, amount, paid_at)"
                " VALUES (:pid, :sid, :mon, 'PAID', :amt, SYSTIMESTAMP)",
                pid=new_payment_id,
                sid=student_id,
                mon=month,
                amt=amount,
            )
            conn.commit()

        # Load the student's contact details (for PDF & email)
        cur.execute("SELECT full_name, email, phone FROM students WHERE student_id = :sid", sid=student_id)
        stud_row = cur.fetchone()
        if not stud_row:
            return jsonify({"success": False, "error": "Student data not found"}), 404
        
        student = {"full_name": stud_row[0], "email": stud_row[1], "phone": stud_row[2]}

        # Create invoice row & PDF
        invoice_id, pdf_path = create_invoice_record_and_pdf(conn, student_id, student, month, amount)

        # Update the payments row to reference the invoice
        cur.execute(
            "UPDATE payments SET invoice_id = :inv WHERE student_id = :sid AND payment_month = :mon",
            inv=invoice_id,
            sid=student_id,
            mon=month,
        )
        conn.commit()

        download_url = url_for('download_invoice', invoice_id=invoice_id)

        return jsonify({
            "success": True,
            "invoice_id": invoice_id,
            "download_url": download_url,
        })

    except Exception as e:
        if conn:
            conn.rollback()
        print(f"Error in mark_paid: {e}")
        return jsonify({"success": False, "error": f"Server error: {str(e)}"}), 500
    finally:
        if conn:
            conn.close()

# -------------------------------
# Route: download_invoice -> serve static PDF file
# -------------------------------
@app.route('/download_invoice/<int:invoice_id>', methods=['GET'])
def download_invoice(invoice_id):
    """
    Send the generated PDF to the browser for download.
    We look up the stored pdf_path in the invoices table and stream the file.
    """
    # Validate invoice_id
    if not isinstance(invoice_id, int) or invoice_id <= 0:
        return "Invalid invoice ID", 400

    conn = None
    try:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT pdf_path FROM invoices WHERE invoice_id = :id", id=invoice_id)
        row = cur.fetchone()
        if not row:
            return "Invoice not found", 404
        
        pdf_path = row[0]
        if not pdf_path:
            return "PDF path not found", 404

        # Convert to Path object for validation
        pdf_path_obj = Path(pdf_path)
        
        # SECURITY: Validate that the path is within the allowed directory
        # This prevents path traversal attacks (../../../etc/passwd)
        try:
            # Resolve the path to get absolute path
            pdf_path_resolved = pdf_path_obj.resolve()
            invoices_dir_resolved = INVOICES_DIR.resolve()
            
            # Check if the resolved path is within the invoices directory
            if not str(pdf_path_resolved).startswith(str(invoices_dir_resolved)):
                print(f"SECURITY WARNING: Attempted path traversal attack with invoice_id {invoice_id}, path: {pdf_path}")
                return "Access denied", 403
                
        except (OSError, ValueError) as e:
            print(f"Error resolving path for invoice {invoice_id}: {e}")
            return "Invalid file path", 400

        # Check if file exists
        if not pdf_path_resolved.exists():
            return "PDF not found on server", 404

        # Check if it's actually a file (not a directory)
        if not pdf_path_resolved.is_file():
            return "Invalid file type", 400

        # Check file size (prevent serving empty or suspiciously large files)
        file_size = pdf_path_resolved.stat().st_size
        if file_size == 0:
            return "PDF file is empty", 404
        if file_size > 50 * 1024 * 1024:  # 50MB limit
            return "File too large", 413

        # Use Flask's send_file to stream the file. Set as_attachment True to prompt download.
        return send_file(str(pdf_path_resolved), as_attachment=True, download_name=f"invoice_{invoice_id}.pdf")
    
    except Exception as e:
        print(f"Error in download_invoice for ID {invoice_id}: {e}")
        return "Server error", 500
    finally:
        if conn:
            conn.close()

# -------------------------------
# Optional: send invoice by email
# -------------------------------
@app.route('/send_invoice', methods=['POST'])
def send_invoice():
    """
    Send an invoice PDF to the student's email address.

    Expected JSON: { "invoice_id": 123 }

    This uses smtplib and EmailMessage to attach the PDF.
    In production prefer a transactional email provider (SendGrid, SES, etc.) with proper credentials.
    """
    try:
        payload = request.get_json()
        if not payload:
            return jsonify({"success": False, "error": "No JSON data provided"}), 400

        try:
            invoice_id = int(payload.get('invoice_id'))
        except (ValueError, TypeError):
            return jsonify({"success": False, "error": "Invalid invoice_id format"}), 400

        if invoice_id <= 0:
            return jsonify({"success": False, "error": "Invoice ID must be positive"}), 400

    except Exception as e:
        return jsonify({"success": False, "error": f"Input validation error: {str(e)}"}), 400

    conn = None
    try:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute(
            "SELECT i.pdf_path, s.email, s.full_name FROM invoices i JOIN students s ON i.student_id = s.student_id WHERE i.invoice_id = :id",
            id=invoice_id,
        )
        row = cur.fetchone()
        if not row:
            return jsonify({"success": False, "error": "Invoice or student not found"}), 404
        
        pdf_path, to_email, full_name = row
        if not pdf_path:
            return jsonify({"success": False, "error": "PDF path not found"}), 404
        
        if not Path(pdf_path).exists():
            return jsonify({"success": False, "error": "PDF file missing"}), 404

        # Validate email address
        if not to_email or '@' not in to_email:
            return jsonify({"success": False, "error": "Invalid email address"}), 400

        # Read the PDF bytes
        try:
            with open(pdf_path, 'rb') as f:
                pdf_bytes = f.read()
        except (IOError, OSError) as e:
            return jsonify({"success": False, "error": f"Cannot read PDF file: {str(e)}"}), 500

        # Create email
        msg = EmailMessage()
        msg['Subject'] = f"Invoice #{invoice_id}"
        msg['From'] = EMAIL_FROM
        msg['To'] = to_email
        msg.set_content(f"Hi {full_name},\n\nPlease find attached your invoice #{invoice_id}.\n\nBest regards")

        # Add attachment
        msg.add_attachment(pdf_bytes, maintype='application', subtype='pdf', filename=f"invoice_{invoice_id}.pdf")

        # Send via SMTP
        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
                server.starttls()
                if SMTP_USER and SMTP_PASSWORD:
                    server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(msg)
        except (smtplib.SMTPException, OSError) as e:
            return jsonify({"success": False, "error": f"Failed to send email: {str(e)}"}), 500

        return jsonify({"success": True})

    except Exception as e:
        print(f"Error in send_invoice for ID {invoice_id}: {e}")
        return jsonify({"success": False, "error": f"Server error: {str(e)}"}), 500
    finally:
        if conn:
            conn.close()


# -------------------------------
# Run the app
# -------------------------------
if __name__ == '__main__':
    # For development only. Use a production-ready server (gunicorn/uwsgi) in production.
    debug_mode = os.getenv('FLASK_DEBUG', 'False').lower() in ('true', '1', 'yes', 'on')
    port = int(os.getenv('PORT', 5000))
    
    print(f"Starting Flask app on port {port}, debug={debug_mode}")
    print("WARNING: This is the development server. For production, use gunicorn or uwsgi.")
    
    app.run(host='0.0.0.0', port=port, debug=debug_mode)


# ===========================================================================
# ---------------------------
# TEMPLATES: (create these files under `templates/`)
# ---------------------------
# Below are the contents for templates/base.html and templates/index.html. Create them
# as separate files in a `templates` directory next to app.py
# ===========================================================================

# ---------------------------
# FILE: templates/base.html
# ---------------------------

"""
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Student Invoices</title>
    <!-- Bootstrap CDN for quick styling -->
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
  </head>
  <body>
    <nav class="navbar navbar-expand-lg navbar-light bg-light mb-4">
      <div class="container-fluid">
        <a class="navbar-brand" href="#">Student Invoices</a>
      </div>
    </nav>

    <div class="container">
      {% block content %}{% endblock %}
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    {% block scripts %}{% endblock %}
  </body>
</html>
"""

# ---------------------------
# FILE: templates/index.html
# ---------------------------

"""
{% extends 'base.html' %}

{% block content %}
<h2>Payments overview</h2>
<p>Click <strong>Mark Paid</strong> to record a payment, generate an invoice, and get a download link.</p>

<div class="table-responsive">
  <table class="table table-bordered table-sm align-middle">
    <thead>
      <tr>
        <th>Student</th>
        <th>Email</th>
        <th>Phone</th>
        {% for m in months %}
          <th>{{ m }}</th>
        {% endfor %}
      </tr>
    </thead>
    <tbody>
      {% for s in students %}
        <tr>
          <td>{{ s.full_name }}</td>
          <td>{{ s.email }}</td>
          <td>{{ s.phone }}</td>

          {% for m in months %}
            <td data-student-id="{{ s.student_id }}" data-month="{{ m }}">
              {% set p = s.payments[m] %}
              {% if p and p.status == 'PAID' %}
                <div class="d-flex gap-2 align-items-center">
                  <span class="badge bg-success">Paid</span>
                  {% if p.invoice_id %}
                    <a class="btn btn-sm btn-outline-primary" href="{{ url_for('download_invoice', invoice_id=p.invoice_id) }}">Download</a>
                  {% endif %}
                </div>
              {% else %}
                <!-- When 'Mark Paid' is clicked we open a small prompt for amount then send AJAX -->
                <button class="btn btn-sm btn-primary mark-paid">Mark Paid</button>
              {% endif %}
            </td>
          {% endfor %}

        </tr>
      {% endfor %}
    </tbody>
  </table>
</div>

{% endblock %}

{% block scripts %}
<script>
// Basic JS to handle clicks and prompt for amount then call /mark_paid
document.addEventListener('DOMContentLoaded', function(){
  document.querySelectorAll('.mark-paid').forEach(function(btn){
    btn.addEventListener('click', async function(e){
      const td = e.target.closest('td');
      const studentId = td.getAttribute('data-student-id');
      const month = td.getAttribute('data-month');

      // prompt for amount (you can replace with a nicer modal if you prefer)
      const amountStr = prompt('Enter amount for ' + month + ':', '0');
      if (amountStr === null) return; // user cancelled
      const amount = parseFloat(amountStr);
      if (isNaN(amount) || amount <= 0){
        alert('Enter a valid amount');
        return;
      }

      // show a simple loading state
      e.target.disabled = true;
      e.target.textContent = 'Processing...';

      try{
        const resp = await fetch('/mark_paid', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ student_id: studentId, month: month, amount: amount })
        });
        const data = await resp.json();
        if (data.success){
          // Replace the button with 'Paid' badge and download link
          td.innerHTML = `<div class="d-flex gap-2 align-items-center"><span class="badge bg-success">Paid</span> <a class="btn btn-sm btn-outline-primary" href="${data.download_url}">Download</a></div>`;
        } else {
          alert('Error: ' + (data.error || 'Unknown error'));
          e.target.disabled = false;
          e.target.textContent = 'Mark Paid';
        }
      } catch(err){
        alert('Network error');
        e.target.disabled = false;
        e.target.textContent = 'Mark Paid';
      }
    });
  });
});
</script>
{% endblock %}
"""

# ===========================================================================
# ---------------------------
# STATIC: (you can also place JS into static/js/main.js; above we inlined it in the template)
# ---------------------------
# The small JS needed is already inlined in templates/index.html for simplicity.
# If you prefer to split it into a static file, create static/js/main.js and move the code there.
# ===========================================================================

# ===========================================================================
# ---------------------------
# Database DDL (Oracle) - example
# ---------------------------
# Run these statements in your Oracle DB to create the required tables and sequences.
# Adapt types, constraints and sizes to your needs. This example is intentionally simple.
# ===========================================================================

"""
-- Create students table
CREATE TABLE students (
  student_id NUMBER PRIMARY KEY,
  full_name VARCHAR2(200) NOT NULL,
  email VARCHAR2(200),
  phone VARCHAR2(50)
);

-- Create payments table; payment_month stored as 'YYYY-MM' text for simplicity
CREATE TABLE payments (
  payment_id NUMBER PRIMARY KEY,
  student_id NUMBER REFERENCES students(student_id),
  payment_month VARCHAR2(7), -- e.g. '2025-09'
  status VARCHAR2(20),       -- e.g. 'PAID' or 'UNPAID'
  amount NUMBER(12,2),
  invoice_id NUMBER,         -- FK to invoices (nullable)
  paid_at TIMESTAMP
);

-- Create invoices table
CREATE TABLE invoices (
  invoice_id NUMBER PRIMARY KEY,
  student_id NUMBER REFERENCES students(student_id),
  invoice_number VARCHAR2(50),
  amount NUMBER(12,2),
  created_at TIMESTAMP,
  pdf_path VARCHAR2(4000)
);

-- Sequences for primary keys (Oracle pattern)
CREATE SEQUENCE students_seq START WITH 1 INCREMENT BY 1 NOCACHE;
CREATE SEQUENCE payments_seq START WITH 1 INCREMENT BY 1 NOCACHE;
CREATE SEQUENCE invoices_seq START WITH 1 INCREMENT BY 1 NOCACHE;

-- Example: sample data
INSERT INTO students (student_id, full_name, email, phone) VALUES (students_seq.NEXTVAL, 'Aman Kumar', 'aman@example.com', '9999999999');
INSERT INTO students (student_id, full_name, email, phone) VALUES (students_seq.NEXTVAL, 'Rohit Sharma', 'rohit@example.com', '8888888888');
COMMIT;
"""

# ===========================================================================
# ---------------------------
# SAMPLE .env content
# ---------------------------
# Create a .env file at the project root with these environment variables for local testing.
# ===========================================================================

"""
DB_USER=app_user
DB_PASSWORD=app_password
DB_DSN=127.0.0.1:1521/XEPDB1
INVOICES_DIR=./invoices
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=your_smtp_user
SMTP_PASSWORD=your_smtp_password
EMAIL_FROM=your_email@example.com
SECRET_KEY=replace-with-random-secret
"""

# ===========================================================================
# ---------------------------
# Final notes / explanation (short)
# ---------------------------
# - Connection management: We use an oracledb connection pool when available. get_connection() must be
#   closed after use to return connections to the pool. This prevents opening hundreds of DB connections in a web
#   environment. For robust apps set larger max pool size and tune min/increment according to concurrency.
# - Flask routes:
#     - '/' renders the main table with students and months.
#     - '/mark_paid' is an AJAX POST endpoint which updates payments, generates an invoice record, builds the PDF,
#       and returns a download URL.
#     - '/download_invoice/<invoice_id>' returns the generated PDF to the browser.
#     - '/send_invoice' optionally emails the invoice (uses SMTP config).
# - PDF generation: ReportLab draws simple text and numbers on an A4 canvas. For more advanced layouts use
#   reportlab.platypus with tables and paragraph styles.
# - Front-end/UI: We use Jinja2 templates to render the table server-side then small client-side JavaScript to
#   call the '/mark_paid' endpoint and update the DOM without a full page reload.

# That completes the example. Copy each section into the proper files (app.py, templates/*.html, create invoices dir)
# Start the Flask server and test. If you want I can also provide a Dockerfile and systemd/gunicorn recipe for production.
# ===========================================================================
