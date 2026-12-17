initialize_command: ./setup.py build
initialize_command: ./setup.py gui
copy_build_artifacts: build src/calibre/plugins *_ui.py :!bypy :!.venv
copy_resource: .build-cache
copy_resource: .cache
copy_resource: .ruff_cache
copy_resource: .venv
copy_resource: translations
copy_resource: resources
copy_resource: ~/.local/share/calibre-dbin
copy_resource: ~/.local/lib/python3.14/site-packages/apify_fingerprint_datapoints
prepend_to_path: develop
pre_commit: ./setup.py fmt

# System Instructions & Project Context

## Project Architecture & Stack
This is a multi-language repository. Adhere strictly to the idiomatic styling, patterns, and type safety of each respective language ecosystem present in the codebase. Do not mix patterns across language boundaries.

## Rules for Code Generation
- **Type Safety**: Enforce strict typing. Never use `any` or loose types.
- **Error Handling**: Implement explicit error handling. Avoid silent failures or empty catch blocks.
- **Dependency Minimization**: Use existing project utilities and native standard libraries before suggesting new external packages.
- **Local Context**: Search the codebase for existing patterns before writing boilerplate structure from scratch.
- **Fast tests**: When writing tests keep them robust, focused and fast, overall runtime of the full test suite is very important.

## Project Execution Workflows
You must always use the following custom scripts to build, verify, and test changes. Do not use generic toolchains such as `pytest`. 

### 🛠️ Build Commands
Execute these commands to compile all modules and check for syntax or type errors:
```bash
./setup.py build && ./setup.py rapydscript
```

### 🧪 Test Commands
Execute this command to run the test suite across all language domains:
```bash
./setup.py test
```

To isolate testing to a specific test use, use the test name without the leading
"test" prefix. For example, to run a python test named test_my_function, use
```bash
./setup.py test my_function
```

To test changes to recipes for news download, you can run them as:

```bash
ebook-convert recipes/filename.recipe output.epub --test
```

When writing tests if the test needs a QApplication, it must run in a worker
process.

When making changes to pyj files, you might need to clear the build cache in 
.build-cache/pyj before re-building otherwise you get circular import errors.

## Verification Pipeline
Before declaring a task complete, you must follow this exact verification lifecycle:
1. Run the local **Build Command** to guarantee zero compilation or compilation-stage type errors.
2. Run the local **Test Command** 
3. If errors occur, analyze the output logs completely before writing a fix. Do not guess.
4. Run `/setup.py check --fix --no-editor && ./setup.py type_check` to ensure all files pass quality checks 
