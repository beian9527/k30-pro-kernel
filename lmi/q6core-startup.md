# Q6CORE startup ordering (ABI82)

On lmi, ADSP `ADSP.HT.5.3-00589-SM8250-1`, variant
`8250.adsp.prodQ`, is loaded from `qcom/sm8250/xiaomi/lmi/adsp.mdt`.
The installed MDT SHA256 is
`830a0f4fb7b11051b0e02ca66f4bd92128c4647a11ce02cdbd3e9e2db159d124`.
The matching version string is exposed by qcom_socinfo and embedded in
adsp.b04 (SHA256 `69a0d88397c1fefefe72998f55d9ca27edcdb729bc071ebd2a4849e9da1232e2`).

`0x16` in APR_BASIC_RSP_RESULT is APR_ENOSERVICE, "Operation sent to an
unregistered service", according to Qualcomm's APR error definitions:

- [apr_errcodes.h, lines 71–72](https://github.com/David112x/android-firmware-qti-sdm660/blob/b5e5bb9ed6c92442fd502b3e726d7c8024dc0763/adsp_proc/apr/api/apr_errcodes.h#L71-L72)
- [aprv2_drv.c, default dispatch, lines 120–131](https://github.com/David112x/android-firmware-qti-sdm660/blob/b5e5bb9ed6c92442fd502b3e726d7c8024dc0763/adsp_proc/apr/core/src/aprv2_drv.c#L120-L131)

The default router dispatch returns this status when the destination service
has no registered handler. It is distinct from unsupported (3), bad parameter
(2), and not implemented (0x11). The Linux q6dsp-errno.h does not define it;
Lineage adsp_err.c treats index 22 as its ADSP_ERR_MAX sentinel. That HLOS table
is not evidence that APR status 22 means unsupported or a hardware failure.

`0x1292c` is AVCS_CMD_GET_FWK_VERSION; the response is `0x1292d`. This name,
the empty request payload, and zero source/destination ports match both
mainline q6core.c and Qualcomm's vendor q6core.c. It is not
APRV2_IBASIC_CMD_GET_VERSION. See the [vendor command and request](https://github.com/LineageOS/android_kernel_xiaomi_sm8250/blob/a04dba03999b36cc8f472c014063395b41fb1022/techpack/audio/dsp/q6core.c#L544-L558)
and [vendor definitions](https://github.com/LineageOS/android_kernel_xiaomi_sm8250/blob/a04dba03999b36cc8f472c014063395b41fb1022/techpack/audio/include/dsp/apr_audio-v2.h#L11696-L11720).
The token is an opaque response correlation value. apr_send_pkt routes all
these version requests to ADSP CORE (domain 4, service 3), regardless of which
service's entry the caller wants from the returned version table.

The two ABI81 WARNs had tokens 2 and 3, both addressed to CORE. AFE already
waits for AVCS_CMD_ADSP_EVENT_GET_STATE before querying versions or publishing
children. ASM and ADM queried immediately on PDR UP, ignored the returned
error, and published their children. PDR UP alone does not establish that
remote static services have registered. ABI82 gives ASM/ADM the same existing
readiness prerequisite and -EPROBE_DEFER path as AFE, before allocation,
version lookup or publication. No delay, new retry loop, status exemption or
WARN downgrade is added. Real version query failures retain the WARN and
negative result, including 0x16. Successful framework and requested service
API versions are reported at info level to establish that actual replies,
rather than a compatibility fallback, were obtained.

Offline coverage executes all three real probe bodies with no CORE, not-ready,
APR_ENOSERVICE, transport failure, timeout, malformed and stale replies, and
successful/explicitly unsupported readiness. Missing-barrier mutants must fail.
Version tests keep 0x16 and other failures negative and uncached with one WARN;
only explicit unsupported may use the legacy fallback. They also check that
only successful framework data generates the version report.

This source analysis identifies the missing ordering prerequisite; ABI82 fresh
boot evidence must establish that version queries succeed on this firmware.
If it does not, preserve the warnings and restore the accepted ABI80 image.
Device evidence and final acceptance are recorded in the integration tree's
out/fix-20261115/FINAL-FIX-REPORT.md continuation, not inferred from offline tests.
