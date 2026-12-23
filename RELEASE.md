# Release checklist

Splicarr is available as source under [GNU GPL v3](LICENSE). Use this checklist before distributing a container image or submitting the project to Unraid Community Applications.

## Publish order

Each step depends on the one before it.

1. Merge the template and the [publish workflow](.github/workflows/publish.yml) to `main`. Unraid and the store read the template and icon from that branch.
2. Finish [Before the first image](#before-the-first-image) and the web server review under [Candidate verification](#candidate-verification).
3. Push the first version tag, for example `git tag v0.1.0 && git push origin v0.1.0`. The workflow stops if the tagged commit is not on `main`. Otherwise it tests the image, pushes `0.1.0` and `beta`, and creates a prerelease with the list of Debian source packages.
4. Run `docker logout ghcr.io && docker pull --platform linux/amd64 ghcr.io/luizfmdr/splicarr:beta`. If the pull is denied, change the package visibility to public on GitHub.
5. Install from the template on Unraid with new state and staging directories and a free port. Complete the installation test under [Unraid Community Applications](#unraid-community-applications).
6. Sign in at [New submission](https://ca.unraid.net/submit/new), add the repository URL, and run **Validate** and **Scan**. Fix the findings, then submit for moderation.
7. After approval, replace the "no published container image" paragraph in the README with the store name and the image tag.

## Before the first image

- [ ] Recheck name conflicts and relevant trademarks before release.
- [ ] Review the source tree, build context and image metadata for secrets, private paths, identifiers and real media. Include the project license and source revision in the image.
- [ ] Audit the exact redistributable image separately. The Debian draft includes Python, CA certificates, MKVToolNix, FFmpeg, LAPSE 2.6.0 (GPL-3.0, with ONNX Runtime and the Silero VAD model) and transitive packages. The tested MKVToolNix package reports GPL-2+ for its main sources and the tested ffprobe reports GPL version 2 or later. Inspect package-specific exceptions, configuration, codecs and dependencies for every build. Preserve notices and license texts. Prepare matching source, modifications and build materials for covered binaries and a compliant way to obtain them alongside each image. Resolve legal or patent questions before distribution. Consult the [Debian source package](https://packages.debian.org/source/trixie/mkvtoolnix), [FFmpeg guidance](https://www.ffmpeg.org/legal.html) and [GNU distribution FAQ](https://www.gnu.org/licenses/gpl-faq.html).

## Candidate verification

- [ ] From a clean export run `sh test-container.sh` with no skips. Build and test Linux amd64 on the target platform and any additional architecture advertised. Record exact base digest, packages, test results and limitations. Review an SBOM, vulnerability report, runtime user, file modes and release provenance.
- [ ] Test against isolated supported Sonarr and Radarr instances using disposable libraries and authorized samples. Verify API base paths, the actual client queue fields, season order, duplicate checks, imports and restart recovery. Test existing records and a lost POST response. Confirm a second poll creates no duplicates.
- [ ] Compare source and output for multi-clip features, 2160p, NTSC and PAL DVDs, multiple audio tracks, subtitles, chapters and alternate cuts. Check sample playback and timing. Validate rejection of protected, incomplete and ambiguous sources. Never publish private fixtures.
- [ ] Test shared paths, fallback copies, low-space behavior and cleanup after restart. Compare inode and device numbers to confirm hardlinks. Verify read-only downloads, no key exposure in logs and no changes to the download client. Check backup and rollback with preserved state.
- [ ] Build a traceable image from the tested public revision. After approval, publish versioned tags and verify anonymous pulls. Only point the proposed beta tag at a tested version. Publish release notes with scope, known limitations, dependencies and support details.
- [ ] Before public distribution review the web server for production suitability, replace or isolate the development HTTP server, verify HTTPS and access controls, test password rotation, write-only API key handling, stale settings conflicts and the live-mode confirmation. Test mobile and desktop layouts with long titles and a large queue.

## Unraid Community Applications

Follow the [submission portal](https://ca.unraid.net/submit/help), [builder guide](https://ca.unraid.net/submit/help/builders), [Docker XML guide](https://ca.unraid.net/submit/help/repository-xml), [profile requirements](https://ca.unraid.net/submit/help/repository-info-xml) and [field reference](https://ca.unraid.net/submit/help/xml-field-reference). Recheck them at release.

- [ ] Ensure the repository is public and active with an OSI-approved root license, a nonempty profile in `ca_profile.xml`, the original icon and one Docker template in `templates/splicarr.xml`. Verify the image path, branch, icon, raw template, project and support URLs anonymously. Confirm the chosen category and beta label.
- [ ] Install the template on a disposable Unraid test machine. The draft uses bridge networking and UID:GID 99:100. Set the web password, select downloads and staging, and connect the apps in the web interface. Unraid creates missing directories as 99:100. Test missing settings, dry run, live opt-in, update, restart, review and uninstall. Verify the port mapping, authenticated setup and settings persistence without privileged access. Check CLI operation with the web port disabled.
- [ ] With authorization for catalog work, use [New submission](https://ca.unraid.net/submit/new). Run **Validate** then **Scan** after each meaningful XML change. Resolve findings, review the generated listing and obtain final approval before submitting for moderation. Local XML checks cannot certify portal acceptance.
- [ ] Maintain support, document updates, test new Unraid releases, label experimental builds and notify moderators if maintenance ends. See [Unraid's maintenance guidance](https://docs.unraid.net/unraid-os/manual/applications/).
