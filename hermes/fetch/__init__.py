"""hermes fetch <name>: the fetchers (docs/design.md §4). A fetch is a delivery whose sender is an allowlisted source:
what a fetcher finds becomes an arrival with sender.via = "fetch" and sender.fetch = <name>, and goes through the same
door and the same Janus check as anything a device sends. Each fetcher is a module here; today github (issue #10)."""
import os
import sys

NAMES = ("github",)


def run(name, env=None, out=None):
    """Run one fetcher; returns the exit status."""
    env = os.environ if env is None else env
    if name == "github":
        from hermes.fetch import github
        return github.run(env, out)
    print("hermes fetch: there is no fetcher named %r (there is %s)" % (name, ", ".join(NAMES)), file=sys.stderr)
    return 2
