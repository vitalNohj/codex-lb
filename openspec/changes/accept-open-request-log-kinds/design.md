## Decisions

- Keep the known Zod enum values first and use a branded string fallback. The brand preserves known literals in the inferred types and does not alter the string from the backend.
- Use one display helper for the request log table and details. Keep existing labels and table visibility for existing known kinds. Label web search in each locale and display unknown kinds verbatim.
- Preserve existing defaults and nullability. Keep validation for non-string kinds and unrelated fields.
