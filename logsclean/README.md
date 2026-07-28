# Videoword cleanup

Use the BAT launcher with an article target or an outer-project target:

    logsclean.bat zrsy7/zrsy7/A
    logsclean.bat zrsy7/A

Add --dry-run to preview without logs or state changes. Levels only move
forward from A to B to C.

- A removes completed runtime logs in the selected scope.
- B retains complete fin directories and RAG data, then removes generation
  state and intermediate output files.
- Article C is the terminal article cleanup while retaining its final files.
- Project C verifies and archives every complete fin, releases only this
  project's shared document-cache references, and removes the outer project.

Blocked operations print the reason and preview command, then wait for Enter
when launched through the PowerShell or BAT wrapper.

## Pro cleanup

`logscleanpro.bat` performs the same deletion levels without checking locks,
registrations, workflow completion, `latest.json`, final-file completeness,
cleanup state, archive state, or shared-cache consistency:

    logscleanpro.bat zrsy7/zrsy7/B --dry-run
    logscleanpro.bat zrsy7/C --dry-run

- A directly removes runtime logs in the selected scope.
- B also removes workflow state and all run contents except `fin`; it keeps
  `latest.json` when present.
- Article C has the same retained files as article B.
- Project C permanently removes the complete outer project without creating
  an archive or modifying the shared document cache.

Pro operations do not read or update normal cleanup state. Their audit records
are written under `logsclean/logs-pro`. Target syntax and workspace path
confinement remain enforced. Use `--dry-run` before destructive runs.
