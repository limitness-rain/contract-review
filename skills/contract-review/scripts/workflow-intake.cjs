"use strict";

// Use the same clause locator and version pairing as the offline HTML.
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

try {
  const input = JSON.parse(fs.readFileSync(0, "utf8"));
  const context = vm.createContext({TextEncoder, TextDecoder, input, packageFieldNames:input.fields});
  for (const file of ["package-codec.js", "legacy-word.js", "package-intake.js"]) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, file), "utf8"), context, {filename:file});
  }
  if (input.legacy_word_path) context.wordBytes = Uint8Array.from(fs.readFileSync(input.legacy_word_path)).buffer;
  const result = vm.runInContext(input.legacy_word_path ? "JSON.stringify(readLegacyWord(wordBytes))" : input.check_clauses ? `
    JSON.stringify(input.contracts.map(({blocks,clauses,intake_layout})=>{
      const original = intakeWordLayout(blocks);
      const adjusted = intake_layout?.length ? intakeAdjustedLayout(blocks,intake_layout) : null;
      return clauses.map(clause=>{
        const text = officeCompact(clause);
        const count = findIntakeClause(original,text).matches.length;
        return count || (adjusted ? findIntakeClause(adjusted,text).matches.length : 0);
      });
    }));
  ` : `
    if (input.diagnose_layout) input.initial_blank_cleanup = cleanInitialPackageFields(input.rows);
    const repairs = locateIntakeContracts(input.contracts,input.rows,input.diagnose_layout);
    if (input.diagnose_layout) {
      delete input.diagnose_layout;
      input.layout_repairs = repairs;
      input.layout_checks = intakeLayoutChecks(repairs);
    }
    if (input.paired) input.version_pair = intakeVersionPair(input.contracts,input.rows);
    else {
      const pairs = detectIntakeVersionPairs(input.contracts,input.rows);
      if (pairs.length) input.version_pairs = pairs;
    }
    JSON.stringify(input);
  `, context);
  process.stdout.write(result);
} catch (error) {
  process.stderr.write(error.message+"\n");
  process.exitCode = 1;
}
