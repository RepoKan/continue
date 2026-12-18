# AMD Local AI — K Knowledge Supporting only

Scope: **project-only**. This directory is not a global Lemonade install.

Requested profile:

- Model: `Qwen2.5-Coder-7B-Instruct-GGUF`
- Recipe/backend family: `llamacpp`
- Universal packaged fallback: `llamacpp:vulkan`
- Local API: `http://127.0.0.1:13305/api/v1`
- Model storage: project-local `vendor/lemonade/models`

## Setup status

This bundle does not ship `scripts/install_linux.sh` or `INSTALL_STATE.json`. The AMD/Lemonade local runtime is not installed or verified by this repository, and local install status is unavailable.

Use this profile only after an approved external installer is supplied and the live `GET /api/v1/models` catalog confirms the exact model. If the exact legacy model name `Qwen2.5-Coder-7B-Instruct-GGUF` is absent, stop and do not substitute another model. Do not claim local inference ran unless the runtime is installed, healthy, and produced a result.
