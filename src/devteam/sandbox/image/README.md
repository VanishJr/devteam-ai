# Sandbox image

The Dockerfile and the in-container test runner are added by backlog item B-06.

- Base image pinned by digest, non-root user.
- Python 3.13 and a pinned numpy. The MBPP+ hidden tests need numpy; it is the only third-party
  package. The same image is used for the agents' own tests and for scoring, so code behaves the
  same in both.
- The runner executes the code and each test, and prints one JSON line per finished test.
- The image never has network access at run time.
