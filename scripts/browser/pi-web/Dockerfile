# Playwright with its browsers, plus kubectl (pod exec, scale) from the pinned upstream image.
# The image tag and @playwright/test in package.json must name the same version: the npm package launches the browser
# builds of its own version, and those are the ones this image ships. renovate.json groups the two updates, and
# scripts/tests/test_pi_web_playwright_versions.py fails CI when they differ.
FROM mcr.microsoft.com/playwright:v1.66.1-noble
COPY --from=registry.k8s.io/kubectl:v1.38.0 /bin/kubectl /usr/local/bin/kubectl
WORKDIR /work
