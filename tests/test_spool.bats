#!/usr/bin/env bats
load helpers/tmux_guard.bash
# Dispatch-level and filesystem end-to-end tests for `ccm spool` —
# the CLI is tmux-free (queue inspection / withdrawal), so these run
# the real bash → python path against an isolated data dir. Delivery
# itself is covered by tests/test_spool.py (pytest).

setup() {
    CCM_ROOT="$(cd "$(dirname "$BATS_TEST_FILENAME")/.." && pwd)"
    export CCM_TMP_DIR="$(mktemp -d)"
    export CCM_DATA_DIR="$(mktemp -d)"
    # The server on tmux's default socket, named here so it is not asked.
    export TMUX="$(cd /tmp && pwd -P)/tmux-$(id -u)/default,1,0"
}

teardown() {
    rm -rf "$CCM_TMP_DIR" "$CCM_DATA_DIR"
}

@test "spool: --help prints usage" {
    run bash "$CCM_ROOT/ccm" spool --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"Usage: ccm spool"* ]]
}

@test "spool: empty queue lists cleanly" {
    run bash "$CCM_ROOT/ccm" spool list
    [ "$status" -eq 0 ]
    [[ "$output" == *"No queued messages"* ]]
}

@test "spool: a queued file is listed with its preview" {
    mkdir -p "$CCM_DATA_DIR/spool/demo"
    printf 'review the draft please\n' > "$CCM_DATA_DIR/spool/demo/1700000000000-tester.msg"
    run bash "$CCM_ROOT/ccm" spool list
    [ "$status" -eq 0 ]
    [[ "$output" == *"demo:"* ]]
    [[ "$output" == *"1700000000000-tester"* ]]
    [[ "$output" == *"review the draft please"* ]]
}

@test "spool: cancel withdraws a queued message" {
    mkdir -p "$CCM_DATA_DIR/spool/demo"
    printf 'withdraw me\n' > "$CCM_DATA_DIR/spool/demo/1700000000000-tester.msg"
    run bash "$CCM_ROOT/ccm" spool cancel 1700000000000-tester demo
    [ "$status" -eq 0 ]
    [ ! -f "$CCM_DATA_DIR/spool/demo/1700000000000-tester.msg" ]
}

@test "spool: two tmux servers with a project of one name keep their messages apart" {
    [[ -n "$CCM_TEST_REAL_TMUX" ]] || skip "tmux not installed"
    local sock dep first second
    unset TMUX
    mkdir -p "$BATS_TEST_TMPDIR/bin" "$BATS_TEST_TMPDIR/demo"
    cat > "$BATS_TEST_TMPDIR/bin/tmux" <<SHIM
#!/usr/bin/env bash
exec "$CCM_TEST_GUARD_DIR/bin/tmux" -L "\$CCM_TEST_SOCKET" -f /dev/null "\$@"
SHIM
    for dep in claude fzf; do
        cat > "$BATS_TEST_TMPDIR/bin/$dep" <<STUB
#!/bin/sh
[ "\$1" = --version ] && [ "$dep" = claude ] && { echo '9.9.9 (Claude Code)'; exit 0; }
exit 99
STUB
    done
    chmod +x "$BATS_TEST_TMPDIR/bin/"*
    export PATH="$BATS_TEST_TMPDIR/bin:$PATH"
    first=$(ccm_test_new_socket)
    second=$(ccm_test_new_socket)
    for sock in "$first" "$second"; do
        export CCM_TEST_SOCKET="$sock"
        tmux new-session -d -s test -x 100 -y 30 -c "$BATS_TEST_TMPDIR/demo" /bin/sh
        tmux set-option -w -t test:0 @ccm_project demo
        tmux set-option -w -t test:0 @ccm_dir "$BATS_TEST_TMPDIR/demo"
        run bash "$CCM_ROOT/ccm" send demo "message for $sock"
        [ "$status" -eq 0 ]
        [[ "$output" == *"Queued for demo"* ]]
    done

    export CCM_TEST_SOCKET="$first"
    run bash "$CCM_ROOT/ccm" spool list
    [[ "$output" == *"message for $first"* ]]
    [[ "$output" != *"message for $second"* ]]
    run bash "$CCM_ROOT/ccm" spool cancel --all
    [[ "$output" == *"Cancelled 1 "* ]]

    export CCM_TEST_SOCKET="$second"
    run bash "$CCM_ROOT/ccm" spool list
    tmux kill-server
    CCM_TEST_SOCKET="$first" tmux kill-server
    [[ "$output" == *"message for $second"* ]]
}
