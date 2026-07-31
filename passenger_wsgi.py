import sys
import os

# Add the current directory to the system path
sys.path.insert(0, os.path.dirname(__file__))

# Import the Flask application instance as 'application'
from erongo_portal import app as application
