# Automatic switching: the exact rules

Reference for `cswap auto`, and for the menu bar's auto-switch, which runs the same engine. Everyday use is in the [README](../README.md#automatic-switching).

## Strategies

Set with `--strategy`, or `cswap config set autoswitch.strategy`.

- `best` (default) stays put until the active account nears its limit, then moves to the account with the most quota left.
- `weekly-first` switches at the same lines as `best`, with the same landing rules and hysteresis margin, but among the accounts that qualify it lands on the one whose **weekly window resets soonest** (most quota left breaks ties), so weekly quota that would otherwise expire unused gets spent first. Its at-limit and failover escapes, and the all-over-the-lines case, rank by quota left exactly as `best` does.
- `consume-first` proactively keeps you on the account whose **weekly window resets soonest** — use-it-or-lose-it — switching to a sooner-resetting account (with room to spare) even below the threshold, so perishable weekly quota isn't wasted.
- `priority-consume-first` follows your own ranking first (see *Account priority tiers* below), then the soonest weekly reset within a tier.

## Cooldown and hysteresis

A cooldown (default 5 min) and a hysteresis margin stop it flip-flopping near the threshold: a proactive switch only lands on an account that's below the threshold *and* better than the current one by the margin — a candidate that clears the margin is always taken, but two accounts hovering at the line never ping-pong. When every account is already over its switch lines, it moves to the one with the most quota left before a limit (the lowest usage on its fullest window, whatever line that window carries) under `best`, `weekly-first` and `consume-first` alike, once that account has twice the current one's remaining quota or 3 points more than it, whichever is less. When every account is exhausted it keeps checking on a bounded slow cadence, waking sooner for an imminent reset. `priority-consume-first` does neither: it holds rather than land on an account over its lines (see [Account priority tiers](#account-priority-tiers)).

Under `consume-first` the margin (10 points by default, `autoswitch.hysteresisPct`) is instead the room a landing needs. A move made below the threshold only lands on an account with at least that many points left under every one of its lines, each window against its own line: the cooldown that move starts would otherwise hold it on an account that crosses its line minutes later. Setting the margin to 0 removes that bar. A move forced by the active account's line prefers targets with that room, under `weekly-first` too, and still takes the soonest reset when none has it. An at-limit or failover escape lands on an account below its lines before one over them under every strategy; under `consume-first` it keeps the soonest-reset order only among accounts with that room, and otherwise takes the one with the most quota left.

## A separate line for the weekly windows

Set with `--weekly-threshold 97`, or `cswap config set autoswitch.weeklyThreshold 97`.

One threshold compared against the busiest window forces the same number on windows that want different ones — the 5-hour window recycles in hours (an overshoot costs one interrupted turn), while the weekly window is the budget (quota unspent before its reset is gone). With a weekly line, the 7-day window and any per-model window (`--model`) are judged against it and the threshold keeps governing the 5-hour window; every window is compared against its own line, so 7d 93% under a 97 line holds while 5h 95% under an 85 line switches, and the log names the window it measured (`7d 93% < 97%`). Points on different windows are not the same amount of work — the lines are comparable, the clocks are not.

## Per-account threshold

`cswap threshold <num|email> <pct>` gives one account its own switch-away line (40–99.9) in place of the global one: auto-switch leaves that account when *its* line is reached and prefers candidates still under *theirs*, with ranking and the hysteresis margin counting room under each account's own line rather than raw headroom. Like the global threshold it is a switch-away line, not a hard cap — with nothing under its line, or the active account at its limit, it still lands somewhere rather than stall (`priority-consume-first` is the exception: it holds, see below). With a weekly line set, the override applies to the 5-hour window only. Accounts without one keep the global threshold. `cswap threshold` alone lists the default and every override, `--unset` clears one, and the [TUI](../README.md#interactive-dashboard-tui) shows a `th 85%` badge.

## Account priority tiers

`cswap priority <num|email> <tier>` ranks an account for the `priority-consume-first` strategy: higher tiers are used first, accounts without one are tier 0 (valid tiers are 0–1000), and within a tier the account whose weekly window resets soonest goes first. It moves back to a higher tier as soon as that account is usable again (after the cooldown), and it never lands on an account at or over its switch lines — when nothing qualifies, even at the limit, it holds and keeps polling instead of relaxing them. Tiers alone change nothing; `best`, `weekly-first`, `consume-first`, and manual switching ignore them. It uses neither the hysteresis margin nor the exhausted slow cadence described above: equal tiers and reset times keep the active account, and a blocked state keeps polling at the normal interval. `cswap priority` lists every account's tier and `--unset` clears one.

## Holding an account out of rotation

To hold an account out of rotation yourself — a work account you don't want touched, one you're resting — run `cswap disable <num|email>`; `cswap enable <num|email>` puts it back. Disabled accounts are skipped by auto-switch, bare `cswap switch`, and the `best` / `next-available` strategies, but stay fully managed and remain a valid explicit `cswap switch <num|email>` target. They show a `(disabled)` marker in `cswap list`, in the [TUI](../README.md#interactive-dashboard-tui), and in the [menu bar](../README.md#menu-bar-macos) — both of which also let you toggle the state in place (TUI: menu → *Disable / enable account…*; menu bar: *Disable / enable account*).

## Per-model limits

By default only the account-wide 5h/7d windows drive switching. If you work on one model and hit its **weekly per-model limit** first (e.g. Fable), add `--model Fable` (or `cswap config set autoswitch.model Fable`) to fold that model's window into the decision, so it switches off an account whose model quota is spent even while its 5h/7d windows still have room.

**Model names** are Anthropic's own per-model `display_name`s, matched case-insensitively. The exact strings for your accounts are the per-model rows in `cswap list` (e.g. a line reading `Fable: 100%`).

A setup-token account (`cswap add-token`) has a Fable row only with `usage.fableProbe` on, next to `usage.headerProbe`. Without it, `--model Fable` leaves that account's reading shown but not used for switching.

## Accounts with no 5-hour window

When the usage API reports no `five_hour` window for an account (verified Ultra accounts have no 5-hour limit), cswap judges it on its 7-day window and any `--model` window alone and shows no 5h row. A setup-token read through the rate-limit headers (`usage.headerProbe`) is judged the same way when its response carries no 5-hour headers at all; a 5-hour header without a usable utilization fails the reading instead.

## Usage polling

Usage polling is adaptive — a couple of accounts per check, busy alternates watched more closely, and exhausted ones checked about every ten minutes (or slower after 429s) — so API traffic stays flat no matter how many accounts you manage.

## When something fails

It fails safe: if a usage check errors it keeps trusting the last-known numbers, for a bounded time, while retries back off, and an expired token on an idle machine makes it hold rather than fail over (Claude Code refreshes the token on your next message).

The active account is the exception while its usage checks are being rate-limited (a 429). It is the one being used, so its last-known numbers only show how far it had got: enough to act on once they reach a switch line, not enough to stay on. Once they are more than five minutes old the check reports `active-usage-stale`, and after `autoswitch.unhealthyTicks` such checks (about eight minutes after the last good reading by default) it moves, once the cooldown allows, to an account it has just read with at least the hysteresis margin of room under every one of its lines. While no account qualifies it stays and reports `no-verified-target`. An ordinary switch straight back to the account it just left waits until that account's usage has been read again. One refused check is enough to start this, so an account that was fine can be left early.

An account whose refresh token has died is quarantined and reported until you either sign it in again with `cswap login N`, or replace its stored credentials from a known-good export — a plain `cswap import backup.cswap` replaces dead-token slots on its own (`--force` is still required to replace other existing accounts; note a stale export can carry an already-superseded token). When the new login is the active one, a later usage check saves it without `cswap add`, once the profile endpoint confirms it belongs to that account; until then the account stays reported and the check is retried with the usual backoff. API-key accounts are never rotated onto unless you pass `--include-api-key-accounts`.

## Running alongside Claude Code

Runs safely alongside Claude Code: switches take the same credential locks Claude Code uses, so a swap never collides with a token refresh.

## Cron and systemd timers

For cron/systemd timers, `--once` reports the outcome in its exit code (`0` switched, `1` error, `2` nothing to do, `3` blocked — no viable target), and `--json` emits one JSON event per line:

```bash
*/5 * * * * cswap auto --once --json >> ~/.cswap-auto.log 2>&1
```

## Defaults

Defaults like the threshold and cooldown are configurable with `cswap config set autoswitch.threshold 80` — flags override them (see [Configuration](../README.md#configuration)).

## agy 자동 전환

`cswap config set agy.autoswitch.enabled true`로 켠 뒤 `cswap auto`를 시작합니다. 기본값은 꺼짐이며, 루프 실행 중에도 `settings.json` / `settings.local.json` 변경을 감지해 `agy.autoswitch.*` 설정을 다시 읽습니다. agy 틱은 Claude Code 루프와 별도 스레드에서 동작해 서로의 대기·조회 시간을 지연시키지 않습니다. Claude Code의 `autoswitch.*` 설정과 `cswap auto`의 임계치 플래그는 Claude Code 쪽에 적용됩니다.

- Gemini 5시간 또는 주간 사용량이 임계치에 도달하면 전환을 시도합니다. `cswap config set agy.autoswitch.threshold 85`로 공통 임계치(기본 90%)를, `cswap config set agy.autoswitch.weeklyThreshold 95`로 주간 임계치를 설정합니다.
- `cswap agy policy main --threshold 85 --priority 10`은 계정별 임계치와 우선순위를 설정합니다. 별도 주간 임계치가 있으면 계정별 임계치는 5시간 창에 적용됩니다. `--threshold default`로 계정별 임계치를 해제합니다. `--disable`은 자동 전환 및 대상 없는 `agy switch`의 후보에서 제외하고, `--enable`은 후보로 복귀시킵니다.
- 현재 저장 계정만 `agy -p /quota`로 조회합니다. `agy.autoswitch.intervalSeconds`는 자동 조회 시도 간격이며 기본값과 최솟값은 300초입니다. 실패한 시도도 간격에 포함됩니다. 수동 `cswap agy usage`에서 성공한 조회도 캐시에 반영합니다.
- `cswap auto` 시작 시 agy 자동 전환 활성 여부와 임계치·간격(또는 활성화 방법)을 한 줄로 출력합니다. 새 사용량을 조회할 때마다 이메일 없이 슬롯 번호·별칭 기준으로 활성 계정과 다른 저장 계정의 캐시된 사용량(`agy Account N [alias]: 5h ... · 7d ... used (switch at ...) | others: ...`) 및 미전환 사유(`agy no switch: below-threshold (...)`)를 출력하며, 조회 간격 사이의 중복 출력은 억제합니다. `--json` 모드에서는 `agy-poll`, `agy-no-switch`, `agy-auto` 이벤트를 JSONL로 출력합니다.
- `cswap agy list`와 `cswap agy list --json`은 비활성 계정에 대해 `agy`를 실행하지 않고 캐시된 Gemini 5시간/주간 사용량(`usage`, 조회 기록이 없으면 `null`)을 함께 표시합니다.
- macOS 메뉴 막대(`cswap menubar`)도 저장된 agy 계정과 캐시된 사용량을 `agy (Antigravity)` 섹션에 표시하며, *Settings → Auto-switch accounts*와 *Settings → Auto-switch agy*(`agy.autoswitch.enabled` 공유)가 모두 켜져 있으면 `AgyAutoSwitch`를 별도 스레드로 함께 실행합니다(자세한 내용은 [menubar.md](menubar.md)).
- 후보가 마지막 사용량 기준 임계치 이상이면 기록된 초기화 시각까지 건너뜁니다. 우선순위가 높은 계정부터 고려하며, 같은 순위에서는 가용한 사용량 기록이 있는 계정을 먼저 선택합니다. 우선순위와 캐시 상태가 같으면 현재 슬롯 다음 번호부터 오름차순으로 순환합니다.
- agy가 실행 중에도 기본 프로필이 바뀝니다. 새 세션은 선택된 로그인을 읽을 수 있습니다. 기존 세션의 계정 전환을 확실히 하려면 해당 세션을 다시 시작합니다. `cswap config set agy.autoswitch.requireIdle true`로 실행 중이거나 프로세스 상태를 확인할 수 없을 때 전환 및 라이브 재적용을 다음 틱으로 미룰 수 있습니다. 한도에 도달한 상태에서 전환이 막히면 경고가 표시됩니다.
- `--dry-run`의 agy 판단은 저장된 사용량만 사용합니다. `--once`는 두 제공자의 결과를 오류(1), 전환 또는 전환 예정(0), 보류(3), 작업 없음(2) 순으로 보고합니다.

`cswap agy move <num|alias> <slot>`은 빈 슬롯으로 이동하거나 두 계정의 번호를 맞바꿉니다. 별칭, 정책, 저장 토큰, 사용량, 활성 표시가 계정을 따라가며 agy가 실행 중에도 사용할 수 있습니다. 번호를 이동한 보관본에는 이후에도 이동을 지원하는 버전의 `cswap agy`를 사용하세요.

### agy 라이브 로그인 재동기화 및 키링

`cswap agy switch`는 선택 슬롯의 고유 ID를 `selected.json`에 먼저 기록한 뒤 라이브 로그인을 게시합니다. 게시 도중 Ctrl-C로 중단되더라도 이미 교체가 끝났을 수 있으므로 `selected.json`은 의도적으로 유지되며, 다음 agy 명령이나 자동 틱이 전환을 마무리합니다.

- 이후 agy 명령이나 자동 전환 틱에서 다른 저장 계정의 토큰이 발견되면 원래 슬롯에 먼저 보존하고 선택 계정을 다시 적용합니다. 다만 라이브 토큰의 `refresh_token`이 그 슬롯의 저장본과 다르고 만료가 저장본보다 엄격히 앞서지 않으면 `agy`로 직접 다시 로그인한 것으로 보고, 기존 보관본을 `recovered/`에 보존한 뒤 슬롯을 갱신하고 선택을 그 계정으로 옮깁니다.
- 같은 이메일과 같은 `refresh_token`에서 만료 시각이 더 늦은 정상 갱신은 직전 세대를 `recovered/`에 쌓지 않고 슬롯만 갱신합니다. `refresh_token`이 다르거나 순서가 불분명한 세대는 만료 시각과 무관하게 비공개 `recovered/`에 최근 5개까지 유지하며, 상한 초과로 오래된 사본을 정리할 때와 `refresh_token`이 다를 때 토큰·이메일 없이 경고 로그를 남깁니다.
- `cswap agy list`는 항상 읽기 전용으로 동작해 라이브 로그인을 수정하지 않고 엇갈림(`reconcilePending`)만 보고합니다. `cswap agy status`는 다른 명령(예: 최대 60초 걸리는 `agy -p /quota`)이 라이브 잠금을 잡고 있을 때 실패하지 않고 재동기화를 건너뛰며 엇갈림을 보고합니다.
- 저장되지 않았거나 불완전한 라이브 로그인은 그대로 둡니다. Google OAuth 데스크톱/CLI의 `refresh_token`은 보통 갱신 시 회전하지 않는다는 전제하에 동작하며, 만약 회전하는 경우 전환 후 새 계정이 갱신한 세대(B2)를 다음 점검 전 이전 프로세스(A2)가 덮어쓰거나 교체 직전 경합이 발생하면 관찰하지 못한 세대를 복구할 수 없습니다.
- **macOS Keychain / Linux Secret Service**: `agy 1.5.21`은 키링(`service="gemini"`, `account="antigravity"`)을 파일(`~/.gemini/antigravity-cli/antigravity-oauth-token`)보다 우선합니다. macOS에서는 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`이 아니면 `cswap agy`가 `/usr/bin/security`로 Keychain 항목을 직접 읽고 교체합니다. 기존 Keychain 항목이 `go-keyring-base64:` 접두사로 시작할 때만 해당 형식으로 덮어쓰며, 항목이 없거나 다른 형식이면 변경 없이 거부하고 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` 사용을 안내합니다. 토큰을 출력하지 않고 현재 접두사만 확인하려면 `security find-generic-password -s gemini -a antigravity -w | cut -c1-18`을 실행합니다(예상 출력: `go-keyring-base64:`). 쓰기 직후 다시 읽어 일치 여부를 검증하며, 불일치 시 이전 값을 `-X` hex 경로로 복원·재검증하고 전환을 롤백합니다. `cswap agy login`은 임시 `$HOME`에 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`을 설정하고 `DBUS_SESSION_BUS_ADDRESS`를 제거해 실제 키링을 건드리지 않습니다. Linux에서 `org.freedesktop.secrets`가 활성화된 경우 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` 없이는 쓰기를 거부합니다(`--allow-keyring`으로 명시적 우회 가능).
