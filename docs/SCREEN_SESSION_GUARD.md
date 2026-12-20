# Screen Session Guard

The desktop GUI keeps a display/system idle-sleep assertion while a reservation
is armed or a feed worker is alive. It releases that assertion after cancellation,
worker completion, or GUI close. This does not change macOS Lock Screen settings,
prevent manual locks, or unlock a session that is already locked.

The GUI's shared RunControl reads the current macOS console-session dictionary
at side-effect checkpoints. A locked or unverified session pauses the worker.
The startup checkpoint runs before the controller's preflight and browser startup;
later checkpoints use the same existing pause/stop mechanism. An in-flight
browser operation cannot be undone and may return before the next checkpoint.

Unlocking alone does not resume the job. The user must press Resume, after which
the session is checked again. Stop remains available while waiting. Both manual
and reserved starts use this path; neither creates an additional login profile.

After a permitted startup, caffeinate -u -t 1 requests display wake. It does not
authenticate or enter a password. No password is accepted, persisted, logged, or
injected by this feature. Local tests mock display wake and all browser actions;
actual locked-session behavior has not been exercised by locking the user's Mac.
