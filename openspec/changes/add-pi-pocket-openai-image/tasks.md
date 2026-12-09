## 1. Drop-in

- [x] Add `openai-image.ts` with `openai_generate_image` and `openai_edit_image`.
- [x] Use the ChatGPT sign-in with codex-lb's image request, or a configured Images API server.
- [x] Save each image in the session's folder and show it in the chat.
- [x] Block the load with an owner message if another copy is installed.
- [x] Document setup, data flow, options, and limits.

## 2. Verification

- [x] Add tests for both request paths, sign-in refresh, errors, validation, file saving, secrets, and the copy guard.
- [x] Run the tests, type check, and lint.
- [x] Generate a real image through a throwaway Pi Pocket and codex-lb.
