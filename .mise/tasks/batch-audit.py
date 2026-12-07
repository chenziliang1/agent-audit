# -*- coding: utf-8 -*-

"""
Audit the sessions that have no stored verdict yet, with a second agent
reviewing the serious findings. Calls the model: every session is paid for.
"""

from agent_app.devtools.batch_audit import main

if __name__ == "__main__":
    main()
