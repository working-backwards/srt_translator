# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- **API key storage documentation corrected.** Prior versions of the GUI manual and architecture docs described the OpenAI API key as being held in "secure storage" via QSettings. This was inaccurate: the key has always been stored as local plaintext in the app's settings file (QSettings `IniFormat`), and that has not changed. Documentation and a new in-app disclosure label now describe storage accurately. If you previously relied on the old claim, no action is required — but if you want stronger protection, rotate the key and use OS-level account protections on the machine running the app.

### Added
- **First-run API key onboarding.** On first launch (when no key is stored), a focused "Welcome to SRT Translator" modal prompts for the OpenAI API key — with a rationale, a "Get an API key" link, a "Test Connection" check, the local-plaintext storage disclosure, and inline validation. This replaces the previous experience where a new user had to discover the requirement by hitting a downstream "No API Key" error and hunt for the settings gear. The key can still be edited later via the gear/Settings dialog.
- In-app disclosure label adjacent to the API key input field, stating that the key is stored locally and unencrypted, with a pointer to rotate at platform.openai.com if exposed.
- Regression tests (`tests/test_api_key_audit.py`) that fail if any code path leaks the API key into log output or batch artifacts.

### Fixed
- **The termbase no longer rewrites the source subtitle.** Termbase entries were swapped into the source subtitle (in whatever language it is) before translation, so the AI received mixed sentences such as "the seleção de produtos of items" or "teams Mergulhar fundo to understand" and often copied them word for word ("a seleção de produtos de itens", "as equipes Mergulhar fundo"). Subtitles are now sent unchanged and every relevant entry is listed in the glossary, where the AI can inflect and place the term. Keep-as-is entries (translation equal to the source term, ignoring case) still have their capitalisation normalised in the subtitle, so "weekly business review" reaches the AI as the name "Weekly Business Review". The subtitle stays in its source language. The `preprocessing_conflict` review reason is gone (it could only happen because of the swap); a termbase entry that contains or equals a DNT term is now logged as a warning at start-up and not used. Expect wording changes wherever a termbase term occurs.
- **A termbase entry no longer breaks a longer protected (DNT) phrase.** Termbase find-and-replace runs before DNT protection, so an entry for a word inside a DNT phrase used to rewrite it: `variation → 波动` turned the DNT book title "Understanding Variation" into "Understanding 波动". Matches inside a longer DNT term are now skipped and the DNT step protects the whole phrase. A termbase key equal to or longer than a DNT term still applies as before; an identical one is still listed in `needs_review.json` as `preprocessing_conflict`.
- **The termbase glossary now reaches the AI.** Since August 2025 the TERMINOLOGY section of the translation instructions was always "(none)": the translator received each language's termbase in a different shape from the one the glossary builder expected, and the builder also lowercased the language code. The glossary now lists the termbase entries still present in each batch after find-and-replace (mainly plurals of English source terms, and keep-in-English entries), and the plain-string fallback gets the same list. Expect small changes in translations where these occur.
- The translator now rejects a nested `{language: {term: translation}}` termbase at its boundary with a clear `TypeError`, instead of merging languages.

### Removed
- The post-translation termbase "restore" step, which never had an effect in the app.
- The unused `allow_global_termbase_fallback` translator parameter.

## [1.0.0] - 2025-02-12

Initial public release of SRT Translator.

### Features
- **Multi-language translation** of SRT subtitle files using OpenAI (gpt-4o-mini)
- **GUI application** (PySide6) with file browser, language selection, and API configuration
- **CLI interface** (`srtx-cli`) with `.env`-based configuration
- **Do-Not-Translate (DNT) lists** to preserve names, brands, and technical terms
- **AI-generated termbases** with per-language translations for consistent terminology
- **Tone control** (casual, neutral, formal) with language-specific adjustments
- **Automatic evaluation** with HTML and Markdown quality reports
- **Subtitle-based processing** that preserves original timing and formatting
- **Progressive retry** with batch-size reduction for reliable translations
- **80 supported languages** including regional variants
