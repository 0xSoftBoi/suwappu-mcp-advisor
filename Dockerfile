FROM oven/bun:1.4.5

WORKDIR /app
COPY src ./src

USER bun
ENTRYPOINT ["bun", "src/advisor.ts"]
CMD ["--catalog"]
