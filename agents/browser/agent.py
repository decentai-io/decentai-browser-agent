"""The Browser agent (see manifest.json).

A real browser, the session's model as the intelligence, and the person
for the two things a browser agent must never decide alone: sign-ins and
irreversible actions. The members watch it on the session's screen and
take it over when a site wants a person.
"""

from standard import AgentBase

from .tools import BrowseTool


class BrowserAgent(AgentBase):
    def tools(self):
        return [BrowseTool(self)]
