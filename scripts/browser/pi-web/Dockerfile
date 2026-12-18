# Playwright 1.66.0 with its matching browsers, plus kubectl (pod exec, scale) from the pinned upstream image.
FROM mcr.microsoft.com/playwright:v1.66.1-noble
COPY --from=registry.k8s.io/kubectl:v1.38.0 /bin/kubectl /usr/local/bin/kubectl
WORKDIR /work
