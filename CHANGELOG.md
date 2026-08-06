# Changelog

## 1.2.0

- Add expiry-aware Zoom Cookie keepalive that validates the PWA session before
  atomically saving refreshed cookies, defers while meetings are active, and
  exposes only non-sensitive refresh status in the console.
- Save refreshed Zoom cookies from authenticated meeting browsers after login,
  after joining, periodically during attendance, and before browser shutdown.
- Add recording and attendance-only modes for immediate and scheduled tasks.
- Keep attendance-only browser sessions active with live screenshots and
  meeting-end detection while skipping audio wait, FFmpeg and media output.
- Refresh the task form, status card and schedule list with mode-aware controls,
  labels and responsive selection cards.
- Allow pending schedules to be edited from the web console, with recalculated
  join times and password-preserving update semantics.
- Allow completed MKV/MP4 files to be deleted from the recording list while
  protecting active recordings and paths outside the recordings directory.
- Detect Zoom meeting and webinar end dialogs inside the PWA webclient iframe,
  including end states that appear while waiting for the first audio signal.
- Add optional direct Zoom account/password login alongside Cookie sessions.
- Make the authentication order explicit: Cookie-only, credentials-only,
  Cookie validation with credential fallback, or anonymous; FFmpeg starts only
  after authentication and meeting join complete.
- Require an explicit account/password sign-in in credentials-only mode; a
  slow or temporarily empty PWA page can no longer be mistaken for a session.
- Give the Zoom login entry, account form, password form and post-submit result
  independent timeout windows so a slow `/signin` render is not rejected early.
- Ignore Zoom's static "protected by reCAPTCHA" footer during login while still
  stopping for an actual visible CAPTCHA challenge or explicit MFA prompt.
- Capture a redacted failure screenshot at every explicit account-login abort
  point before the error is returned to the web console.
- Check the existing Cookie session before filling credentials before each
  recording, preserving Cookie-only and anonymous meeting flows.
- Add HTTPS-only credential management to the web console and non-secret status
  APIs; credentials are atomically persisted with `0600` permissions.
- Stop after one attempt when Zoom requires CAPTCHA, MFA, SSO or other manual
  verification, and redact login content from failure screenshots.

## 1.1.0

- Add a per-recording switch for automatic stop when a Zoom meeting ends.
- Detect common Chinese and English meeting-ended prompts across the main page
  and embedded frames.
- Persist the automatic/manual stop choice for scheduled recordings and show it
  in the web console.
- Enable Debug operation screenshots by default for new recordings.

## 1.0.1

- Prevent incomplete TLS clients and public port scanners from blocking the
  entire web console.
- Perform TLS handshakes in independent request threads with a five-second
  timeout.
- Increase the TCP listen backlog and apply bounded client socket timeouts.

## 1.0.0

- Initial WebMeet Recorder release.
- Add Zoom Cookie login, scheduled joining, MKV/MP4 recording, live captures,
  diagnostics, responsive web console and automated GitHub releases.
