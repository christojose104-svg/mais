"""Initialize EXAMORA's role-separated SQLite databases."""
from app import initialize_database, get_db

if __name__ == "__main__":
    initialize_database()
    print("EXAMORA database is ready.")
