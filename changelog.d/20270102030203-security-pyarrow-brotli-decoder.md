- **Transcript analytics now installs a PyArrow release with a fixed Brotli decoder.** PyArrow
  moves from 24.0.0 to 26.0.1, the first release without the out-of-bounds write described in
  GHSA-9v8h-qqgm-4m35. This only affects installs that turned transcript analytics on; the next
  update replaces the package, and warns if the old version is still there afterwards.
