import sys
import os

# Them thu muc goc vao path de import web_summarizer
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web_summarizer import app
