import os
import sys
from pathlib import Path

# Set before any application import; inherited by child Python processes.
os.environ['APPOINTMENT_BOT_TEST_MODE'] = '1'
support = str(Path(__file__).resolve().parents[1] / 'deploy/test_support')
sys.path.insert(0, support)
os.environ['PYTHONPATH'] = support + os.pathsep + os.environ.get('PYTHONPATH', '')
from test_fence import install
install()
from appointment_bot.config import initialize
initialize()

from scenario_support import booking_scenario, migrated_scenario_template  # noqa: E402,F401
