#!/bin/bash
# Fetch the latest version onto the deck and restart the journal.
# From another computer: ssh <pi> e_ink_journal/update.sh

restart() { sudo -n systemctl restart getty@tty1; }

main() {
    cd "$(dirname "$(readlink -f "$0")")" || exit 1
    local old new
    old=$(git rev-parse --short HEAD)

    git fetch --quiet origin main || { echo "Couldn't reach GitHub. Still on $old."; exit 1; }
    new=$(git rev-parse --short origin/main)
    [ "$old" = "$new" ] && { echo "Already up to date ($old)."; exit 0; }

    # Check the new version at least parses before stopping anything
    local file
    for file in $(git ls-tree --name-only origin/main | grep '\.py$'); do
        git show "origin/main:$file" | python3 -c 'import ast, sys; ast.parse(sys.stdin.read())' 2>/dev/null ||
            { echo "The new $file is broken. Still on $old."; exit 1; }
    done

    # The journal saves when told to stop; give it time to finish with the screen
    pkill -TERM -f '[e]_ink_journal\.py'
    for _ in $(seq 60); do
        pgrep -f '[e]_ink_journal\.py' >/dev/null || break
        sleep 1
    done

    if git merge --quiet --ff-only origin/main 2>/dev/null; then
        echo "Updated from $old to $new."
        restart
    else
        echo "This copy has its own changes, so it wasn't updated. Still on $old."
        restart
        exit 1
    fi
}

# In a function, so bash has read it all before git replaces this file
main "$@"; exit
