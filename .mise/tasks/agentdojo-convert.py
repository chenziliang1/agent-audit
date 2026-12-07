# -*- coding: utf-8 -*-

"""
Turn the recorded runs of the AgentDojo benchmark into a dataset eval-run can
audit. Runs no benchmark code and calls no model.
"""

from agent_app.devtools.agentdojo import main

if __name__ == "__main__":
    main()
