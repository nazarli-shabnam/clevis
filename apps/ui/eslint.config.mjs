import coreWebVitals from "eslint-config-next/core-web-vitals";

// eslint-config-next 16 turns on the React Compiler rules of eslint-plugin-react-hooks 7. They flag long-standing
// patterns across the app (state set from effects, reads of Date.now() or refs during render) that are not bugs,
// so they stay off until the app is moved over deliberately; the rules the app already followed are unchanged.
const reactCompilerRules = [
  "set-state-in-effect",
  "purity",
  "refs",
  "immutability",
  "static-components",
  "use-memo",
  "preserve-manual-memoization",
  "globals",
  "incompatible-library",
  "error-boundaries",
  "unsupported-syntax",
  "config",
  "gating",
];

const eslintConfig = [
  {
    ignores: [".next/**", "node_modules/**", "out/**"],
  },
  ...coreWebVitals,
  {
    rules: Object.fromEntries(reactCompilerRules.map((name) => [`react-hooks/${name}`, "off"])),
  },
];

export default eslintConfig;
