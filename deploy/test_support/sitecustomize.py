"""Inherited guard for Python children of the isolated pytest runner."""
import os
if os.environ.get('APPOINTMENT_BOT_TEST_MODE') == '1':
    from test_fence import install
    install()
