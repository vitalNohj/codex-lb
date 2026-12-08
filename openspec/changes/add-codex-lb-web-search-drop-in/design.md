## Decisions

- Publish a second self-contained file. A runtime import of the original file
  would make the new drop-in depend on the old one.
- Check the header of `extensions/web-search.ts` in Pi Pocket's data folder at
  load time. Match the two headers from the published Codex LB versions, not
  the filename alone: another gallery extension can use the same filename.
  If the file cannot be read, there is no confirmed match.
- Use Pi Pocket's normal load error to give the owner one message, with no
  tools installed by the failed load. When the original file is gone, the
  owner can turn on Codex LB Web Search again.
