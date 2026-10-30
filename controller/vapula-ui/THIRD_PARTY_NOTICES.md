# Third-party notices

Vapula is MIT licensed (see `LICENSE` at the repository root). This file lists
the code and assets in `controller/vapula-ui/` that come from other projects,
with their licenses. Code adapted into `controller/fleet/` from the same
background-agents project is credited in each file's header and in
`controller/fleet/OPEN_INSPECT_LICENSE.txt`.

## OpenHands UI code

Code under `src/openhands/` is copied from https://github.com/OpenHands/OpenHands at commit a8c8fb377761fc7c562f19db1d9da75bba413cb9
(package `@openhands/agent-canvas` 1.24.0). Every file except one matches the upstream file in `src/` byte for byte;
`src/openhands/i18n/declaration.ts` is the key list that the upstream i18n build script generates from
`src/openhands/i18n/translation.json`. The whole upstream repository at that commit is under the MIT license below.

The MIT License (MIT)

Copyright © 2025 OpenHands contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the “Software”), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED “AS IS”, WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

---

## background-agents (Open Inspect)

The latest-snapshot-per-tool-call rule in `src/timeline.ts` is adapted from `packages/web/src/lib/timeline-items.ts` in https://github.com/ColeMurray/background-agents at commit 1fdbd907c03fa6e9531f1896b8eb242ddef5fe25.

MIT License

Copyright (c) 2024 Open-Inspect Contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

---

## Font Awesome icons

`src/openhands/icons/angle-up-solid.svg`, `angle-down-solid.svg`,
`check-circle-solid.svg` and `x-circle-solid.svg` are Font Awesome Free 6.7.1
icons (angle-up, angle-down, circle-check and circle-xmark), carried over with
the OpenHands UI code; the last two arrived without their credit comment. Copyright 2024 Fonticons,
Inc. The SVG icons are licensed under
[Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/);
see the [Font Awesome Free license](https://fontawesome.com/license/free).
Vapula has not changed the included SVG paths since importing them.

## Unicons icons

`src/openhands/icons/u-check-circle.svg`, `u-check-circle-half.svg` and
`u-circle.svg` appear to come from Unicons by Iconscout
(https://github.com/Iconscout/unicons), carried over with the OpenHands UI
code. Unicons is licensed under the
[Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0).

## npm packages

The UI depends on `@openhands/extensions` and `@openhands/typescript-client`
(both MIT, by OpenHands contributors) and on other npm packages listed in
`package.json` and `package-lock.json`. They are installed from npm at build
time, not stored in this repository, and each package ships its own license
file. At the time of writing every runtime dependency is under MIT, ISC, BSD,
Apache-2.0, 0BSD, CC0-1.0, CC-BY-4.0 or Python-2.0; `lightningcss` (MPL-2.0) is
used only at build time and is not modified.

A built UI (`dist/`) bundles those packages. Anyone who redistributes a built
UI should include their license notices, for example with a license-collecting
bundler plugin.

## Agent portraits

`public/avatars/*.webp` were generated by the project owner with an image
model and are included under the project's MIT license.
