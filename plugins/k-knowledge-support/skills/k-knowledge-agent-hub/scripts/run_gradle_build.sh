#!/usr/bin/env bash
# Run a Gradle build task with stacktrace and write a unique timestamped log.
# Usage: scripts/run_gradle_build.sh /path/to/project [task]
set -u
PROJECT_DIR="${1:-.}"
TASK="${2:-assembleDebug}"

if [ -n "${ANDROID_BUILD_LOG_DIR:-}" ]; then
  LOG_DIR="$ANDROID_BUILD_LOG_DIR"
elif [ -d /mnt/data ] && [ -w /mnt/data ]; then
  LOG_DIR="/mnt/data"
else
  LOG_DIR="${TMPDIR:-/tmp}/android_gradle_logs"
fi

cd "$PROJECT_DIR" || { echo "Cannot enter project directory: $PROJECT_DIR" >&2; exit 2; }

if ! mkdir -p "$LOG_DIR" 2>/dev/null; then
  echo "Cannot create log directory: $LOG_DIR" >&2
  exit 2
fi

STAMP="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="$(mktemp "$LOG_DIR/android_gradle_${STAMP}_XXXXXX")" || {
  echo "Cannot create log file in: $LOG_DIR" >&2
  exit 2
}

if [ -f "./gradlew" ]; then
  GRADLE_CMD=(bash "./gradlew")
elif command -v gradle >/dev/null 2>&1; then
  GRADLE_CMD=("gradle")
else
  echo "No Gradle wrapper or gradle command found." | tee "$LOG_FILE"
  echo "Log: $LOG_FILE" >> "$LOG_FILE"
  exit 127
fi

if ! echo "Project: $(pwd)" | tee -a "$LOG_FILE"; then
  echo "Cannot write build log: $LOG_FILE" >&2
  exit 2
fi
if ! echo "Task: $TASK" | tee -a "$LOG_FILE"; then
  echo "Cannot write build log: $LOG_FILE" >&2
  exit 2
fi
if ! echo "Command: ${GRADLE_CMD[*]} $TASK --stacktrace --warning-mode all" | tee -a "$LOG_FILE"; then
  echo "Cannot write build log: $LOG_FILE" >&2
  exit 2
fi

"${GRADLE_CMD[@]}" "$TASK" --stacktrace --warning-mode all 2>&1 | tee -a "$LOG_FILE"
PIPE_STATUS=("${PIPESTATUS[@]}")
GRADLE_STATUS="${PIPE_STATUS[0]}"
TEE_STATUS="${PIPE_STATUS[1]}"
LOG_WRITE_OK=1
if [ "$TEE_STATUS" -ne 0 ]; then
  LOG_WRITE_OK=0
fi
if ! echo "Gradle exit status: $GRADLE_STATUS" | tee -a "$LOG_FILE"; then
  LOG_WRITE_OK=0
fi
if [ "$LOG_WRITE_OK" -eq 1 ]; then
  if ! echo "Log: $LOG_FILE" | tee -a "$LOG_FILE"; then
    LOG_WRITE_OK=0
  fi
fi
if [ "$LOG_WRITE_OK" -ne 1 ]; then
  echo "Failed to write build log: $LOG_FILE" >&2
  if [ "$GRADLE_STATUS" -ne 0 ]; then
    exit "$GRADLE_STATUS"
  fi
  exit 2
fi
exit "$GRADLE_STATUS"
