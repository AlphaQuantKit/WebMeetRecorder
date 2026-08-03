# Changelog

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
