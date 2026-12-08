## Decisions

- Publish one self-contained gallery file. A runtime import of the original
  file would make the gallery drop-in depend on the old one.
- At load, check the first 256 bytes of `extensions/web-search.ts` in Pi
  Pocket's data folder. Match the two published headers, not the filename
  alone: another gallery extension can use the same filename. If the file
  cannot be read, there is no confirmed match.
- Check for a regular file at `extensions/codex-lb-web-search.ts` without
  reading its contents. That filename was unique to the previous gallery drop-in.
- If either old copy is present, use Pi Pocket's load error to name every
  conflicting file in one message and install no tools. The owner can turn
  on OpenAI Web Search again after removing the files in the message.
