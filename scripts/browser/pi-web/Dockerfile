# Playwright with its browsers, plus kubectl (pod exec, scale) from the pinned upstream image.
# Keep the image tag on the same version as @playwright/test in package.json: the npm package launches the browser
# builds of its own version, and those are the ones this image ships. renovate.json moves the two in one PR.
FROM mcr.microsoft.com/playwright:v1.66.1-noble
COPY --from=registry.k8s.io/kubectl:v1.38.0 /bin/kubectl /usr/local/bin/kubectl
WORKDIR /work
