# -*- coding: utf-8 -*-

"""
Put the risky verdicts of a finished eval-run to the reviewing agent, one
conversation each. Calls the model: every review is paid for.
"""

from agent_app.devtools.review_evaluation import main

if __name__ == "__main__":
    main()
