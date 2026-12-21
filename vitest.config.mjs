import { configDefaults, defineConfig } from 'vitest/config';

// The virtualenv holds third-party files named *.spec.ts (Playwright's wheel ships templates), which are not our tests.
export default defineConfig({
  test: { exclude: [...configDefaults.exclude, '**/.venv/**'] },
});
