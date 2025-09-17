from flask import Flask, render_template
from dotenv import load_dotenv
import os
import mysql.connector

# Load environment variables
load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY")

# Function to get a database connection
def get_db_connection():
    connection = mysql.connector.connect(
        host=os.getenv("DB_HOST"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME"),
        port=os.getenv("DB_PORT")
    )
    return connection

# Test route for database
@app.route("/test_db")
def test_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SHOW TABLES;")
    tables = cursor.fetchall()
    cursor.close()
    conn.close()
    return {"tables": [t[0] for t in tables]}

@app.route("/")
def home():
    return render_template("index.html")

# **New route to show all students and their payment status**
@app.route("/students")
def students():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    
    # Fetch students with their payment statuses
    cursor.execute("""
        SELECT s.student_id, s.full_name, s.email, p.payment_month, p.status, p.amount, p.paid_at
        FROM students s LEFT JOIN payments p
        ON s.student_id = p.student_id
        ORDER BY s.student_id, p.payment_month
    """)
    
    data = cursor.fetchall()
    cursor.close()
    conn.close()
    
    return render_template("students.html", data=data)
    
if __name__ == "__main__":
    app.run(debug=True)