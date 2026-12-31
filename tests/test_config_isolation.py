"""Real parent/child configuration isolation; artificial secrets only."""
import os
from pathlib import Path
import subprocess
import sys
import json
import pytest
from appointment_bot import config

def test_schema_never_uses_ambient_optional_values(monkeypatch):
    monkeypatch.setenv('EXTERNAL_HEARTBEAT_URL', 'https://private.invalid/SECRET')
    monkeypatch.setenv('DB_FILE_NAME', 'SECRET.sqlite')
    monkeypatch.setenv('RCLONE_CONFIG_FILE', 'SECRET.conf')
    monkeypatch.setenv('BACKUP_REMOTE_ENABLED', 'true')
    with pytest.raises(Exception):
        config.Settings()  # Required values are not inherited either.
    values=dict(TELEGRAM_TOKEN='fake', CALENDAR_ID='fake', ADMIN_IDS=[1],
                NOTIFY_USER_ID=1, BOT_CONTACT_TG_USERNAME='fake')
    result=config.Settings(**values)
    assert result.EXTERNAL_HEARTBEAT_URL is None
    assert result.RCLONE_CONFIG_FILE is None and not result.BACKUP_REMOTE_ENABLED
    assert 'SECRET' not in str(result.model_dump())

def test_child_ignores_dotenv_secret_files_and_inherited_settings(tmp_path):
    secret=tmp_path/'secret.txt'; secret.write_text('SYNTHETIC_SECRET')
    envfile=tmp_path/'.env'; envfile.write_text('DB_FILE_NAME=SYNTHETIC_SECRET.sqlite')
    env=dict(os.environ, TELEGRAM_TOKEN_FILE=str(secret), EXTERNAL_HEARTBEAT_URL='https://private.invalid/SYNTHETIC_SECRET',
             DB_FILE_NAME='SYNTHETIC_SECRET.sqlite', RCLONE_CONFIG_FILE=str(secret), BACKUP_REMOTE_ENABLED='true')
    code="""
import os,sys
from pathlib import Path
protected={str(Path(sys.argv[1]).resolve()),str(Path(sys.argv[2]).resolve())}
def audit(event,args):
    if event=='open' and isinstance(args[0],str) and str(Path(args[0]).resolve()) in protected:
        raise AssertionError('Synthetic private file was opened')
sys.addaudithook(audit)
from appointment_bot import config
assert 'settings' not in vars(config)
settings=config.initialize()
assert 'SYNTHETIC_SECRET' not in str(settings.model_dump())
assert settings.EXTERNAL_HEARTBEAT_URL is None and settings.RCLONE_CONFIG_FILE is None
assert not settings.BACKUP_REMOTE_ENABLED
import socket
try: socket.getaddrinfo('example.invalid',443)
except PermissionError: pass
else: raise AssertionError('Network guard missing in child')
print('isolated')
"""
    child=subprocess.run([sys.executable,'-B','-c',code,str(secret),str(envfile)],env=env,capture_output=True,text=True)
    assert child.returncode==0,child.stderr
    assert child.stdout.strip()=='isolated'

def test_import_is_pure_and_production_bootstrap_validates_explicit_sources(tmp_path):
    dot=tmp_path/'.env'
    dot.write_text('TELEGRAM_TOKEN=synthetic\nCALENDAR_ID=fake\nADMIN_IDS=[1]\nNOTIFY_USER_ID=1\nBOT_CONTACT_TG_USERNAME=fake\n')
    env=dict(os.environ); env.pop('APPOINTMENT_BOT_TEST_MODE',None)
    code="""
import sys
from appointment_bot import config
assert 'settings' not in vars(config)
try: config.Settings()
except Exception: pass
else: raise AssertionError('Required config accepted')
value=config.initialize(production=True,env_file=sys.argv[1],environ={})
assert value.ADMIN_IDS==[1] and value.CALENDAR_ID=='fake'
print('validated')
"""
    child=subprocess.run([sys.executable,'-B','-c',code,str(dot)],env=env,capture_output=True,text=True)
    assert child.returncode==0,child.stderr
    assert child.stdout.strip()=='validated'
