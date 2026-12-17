# prcool

A terminal list of the GitHub pull requests that need you. It shows what you
have to do, and why it is you who has to do it.

## Install on Arch Linux

With `PKGBUILD`, `prcool.py`, `test_prcool.py` and `README.md` in `~/temp`:

```sh
cd ~/temp
makepkg -si        # runs the tests, builds the package, installs it
gh auth login      # once; skip this if you already use gh
prcool
```

Remove it with `sudo pacman -R prcool`.

## Restarts

- **Sign-in:** `gh` keeps it, in your keyring or its own configuration. prcool
  never sees the token.
- **List:** saved in `~/.local/state/prcool/state.json` after each
  synchronisation, readable only by you. The file is replaced in one step, so a
  power cut leaves either the old or the new list.

On start, prcool shows the saved list at once and then updates it, again every
five minutes while it is open. Without a network you keep the saved list.

## Keys

| Key | Does |
| --- | --- |
| `↑` `↓` or `j` `k` | move |
| `PgUp` `PgDn`, `g` `G` | page, first, last |
| `←` `→` or `Tab` | next view |
| `1` `2` `3` `4` | by date, repository, action, reason |
| `Enter` | open in the browser |
| `r` | synchronise now |
| `q` | quit |

## Options

| Option | Does |
| --- | --- |
| `--by date\|repo\|action\|why` | first view |
| `--list` | print the list and exit |
| `--offline` | start from the saved list, synchronise only on `r` |
| `--interval MINUTES` | time between synchronisations |
| `--theme dark\|light` | background of your terminal |

## What is listed

| Action | When | Date shown |
| --- | --- | --- |
| Review | your review, or your team's, is requested | last request to you |
| Re-review | you requested changes and the branch has new commits | last commit |
| Changes requested | a reviewer requested changes and was not asked again | that review |
| Open comments | someone else spoke last in an unresolved review thread | that comment |
| Merge conflict | the branch conflicts with its base | last update |
| Failing checks | the checks of the last commit failed | last commit |
| Ready to merge | approved, no failing or running checks, no open threads | last approval |
| Mentioned | you were mentioned and have not commented or reviewed | last update |
| Assigned | you are assigned and nothing above applies | assignment |

| Reason | Meaning |
| --- | --- |
| Code owner | CODEOWNERS names you, or a team of yours |
| Requested | someone asked for you, or for a team of yours |
| Earlier reviewer | your request for changes is still open |
| Author, assignee | it is your pull request, or it is assigned to you |
| Mentioned | someone wrote your name |

A review can be requested for several reasons. The "Why" view then lists it
under each of them.

Limits:

- Archived repositories are left out.
- Drafts are not listed for conflicts, failing checks or merging.
- Comments outside review threads are noticed only if they mention you.
- If GitHub withholds a part, for example because an organisation needs single
  sign-on, a notice above the list says so.

## Colours

The colours are those of CERN ROOT's `kCool` (palette 109). Its blues and
violets are too dark to read as text on a dark background, so prcool lightens
each colour just enough to be readable, or darkens it with `--theme light`.
Terminals without true colour get the nearest of 256 colours, and `NO_COLOR`
turns colours off.
