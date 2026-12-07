# -*- coding: utf-8 -*-

"""
Replay a dataset's sessions through the call gate, one decision per recorded
tool call. Calls the model: every decision no rule makes is paid for.
"""

from agent_app.devtools.gate_evaluation import main

if __name__ == "__main__":
    main()
