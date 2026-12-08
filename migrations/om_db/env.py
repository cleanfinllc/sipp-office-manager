import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from migrations._env_shared import run_migrations
run_migrations("om_db")
