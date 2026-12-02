# KDCube Builder Plugin

This is the installable Claude Code plugin shipped by the local marketplace in the parent directory.

Main skills:

- `/kdcube-builder:bundle-builder`
  - bundle SDK/docs index and implementation guidance
- `/kdcube-builder:bootstrap-local <bundle-id> <bundle-path>`
  - generates a clean local descriptor set for one bundle
- `/kdcube-builder:local-runtime <action ...>`
  - starts KDCube, reloads a bundle, stops the runtime, or runs the shared bundle suite
- `/kdcube-builder:instances <action ...>`
  - provisions, inspects, lists or deprovisions an instance copied from a prepared seed environment (cli-README section 12)

Generated local state is kept under `${CLAUDE_PLUGIN_DATA}`:

- `profiles/<profile>/descriptors`
- `profiles/<profile>/managed-bundles`

The plugin does not copy customer descriptors. It generates a minimal local descriptor set intended for bundle development.
