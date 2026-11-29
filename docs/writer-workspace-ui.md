# Writer workspace UI

This is a presentation-only enhancement of the existing Jinja/FastAPI UI.

- `chapter_test.html` keeps every original field, action, approval and mode. Panel wrappers are progressively enhanced by `workspace.js`; without JavaScript all fields remain available.
- `workspace.js` switches visible editor sections without disabling controls. Original `app.js` still owns mode-dependent fields and confirmation. Native validation reveals the first invalid section. Character counts exclude whitespace and do not claim to be model tokens.
- No autosave, local storage, model call, API endpoint or schema was added. Unsaved status is explicit. Submission feedback respects cancelled confirmation and resets on browser history restoration.
- `workspace.css` provides the shared neutral visual layer, responsive editor/navigation and document typography. Existing project, stage, workflow and memory pages keep their content and actions, with a generated heading directory.
- The wheel includes CSS as well as scripts and templates.

## Verification

Run the project's normal `python -m pytest` suite.

Optional read-only live browser smoke: `node tests/workspace_ui.cjs`, with the existing local test server on port 8001, Edge installed, and Playwright resolvable (or `PLAYWRIGHT_MODULE` pointing at an installed package). This environment-specific smoke checks existing sample project URLs, never submits forms or calls models. It checks editor navigation, 5000-character text retention, submitted-field identity, hidden-field validation, modes, disabled controls, no-JavaScript fallback, 1440/900/390px layouts, and cancelled/accepted submission feedback via synthetic events only. Screenshots are local ignored artifacts under `.superpowers`.

Automatic saving and editing an existing project name are deliberately not simulated; both would require additional backend behavior outside this change.
