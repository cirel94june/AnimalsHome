# Private TG Codex isolated runtime — OFFLINE candidate only

Not installed, enabled, or ready for real subscription traffic. The fixed
socket has no public HTTP endpoint and accepts no client-selected command.
A root administrator must review and install immutable executable/config files,
create a dedicated unprivileged user, provision the persistent lease separately,
and ensure no other caller can connect or replace the endpoint. The socket
is owned by aionshome; the service is a different UID. Never run the test
broker as the production runner.

The unit deliberately denies external networking. Its runtime and cgroup
limits are process limits, not subscription token/currency limits. The
runner does not copy login documents or enable Codex tools. The actual
CLI version, immutable executable and isolated configuration, disabled tool
capabilities, filesystem visibility, effective systemd sandbox, outbound
allowlist, account-refresh coordination and usage policy must all be
reviewed and tested separately before any online version. ProtectSystem
does not by itself hide every readable host file. Do not populate the
profile with production credentials during offline validation.

The client uses the fixed read-only manager state, never systemctl start/stop
or arbitrary sudo. A partial socket activation without a confirmed handshake
and invocation cannot be called clean; the persistent lease stays active.
The configured RuntimeMaxSec + TimeoutStopSec bound a stuck unit; a missing
cleanup receipt blocks the next call rather than retrying. No proof of no
upstream charge follows from local process cleanup. Never reset a lease just
because the app restarted. The real systemd service must be verified for
socket activation, peer identity, network/filesystem isolation, and
whole-cgroup teardown before use. Current tests use local synthetic sockets
and state fixtures, not a running privileged unit.
