import { defineConfig } from 'vitest/config';

export default defineConfig({
  test: {
    include: ['tests/**/*.test.ts'],
    environment: 'node',
    // Tests open in-memory SQLite per-test and bind ad-hoc Express apps; no
    // shared state. Default thread pool is fine.
  },
});
