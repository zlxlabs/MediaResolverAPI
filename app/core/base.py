"""SQLAlchemy declarative base shared by ORM models and database setup."""

from sqlalchemy.ext.declarative import declarative_base

Base = declarative_base()
