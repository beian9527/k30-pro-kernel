// SPDX-License-Identifier: GPL-2.0-only
//
// ASoC driver for NXP/Goodix TFA9874 speaker amplifier

#include <linux/bitfield.h>
#include <linux/delay.h>
#include <linux/gpio/consumer.h>
#include <linux/i2c.h>
#include <linux/module.h>
#include <linux/regmap.h>
#include <sound/pcm_params.h>
#include <sound/soc.h>

#define TFA9874_SYS_CTRL		0x00
#define TFA9874_SYS_CTRL_PWDN		0
#define TFA9874_SYS_CTRL_I2CR		1
#define TFA9874_SYS_CTRL_AMPE		3
#define TFA9874_SYS_CTRL_DCA		4
#define TFA9874_SYS_CTRL1		0x01
#define TFA9874_SYS_CTRL1_MANSCONF	BIT(2)
#define TFA9874_AUDIO_CTR		0x02
#define TFA9874_AUDIO_CTR_AUDFS_MSK	GENMASK(3, 0)
#define TFA9874_REVISION		0x03
#define TFA9874_REVISION_REV_MSK	GENMASK(7, 0)
#define TFA9874_REVISION_ID		0x74
#define TFA9874_KEY1			0x0f
#define TFA9874_TDM_CONFIG0		0x20
#define TFA9874_TDM_CONFIG0_TDME	4
#define TFA9874_TDM_CONFIG0_TDMCLINV	BIT(6)
#define TFA9874_TDM_CONFIG0_TDMNBCK_MSK	GENMASK(15, 12)
#define TFA9874_TDM_CONFIG1		0x21
#define TFA9874_TDM_CONFIG1_TDMSLOTS_MSK GENMASK(3, 0)
#define TFA9874_TDM_CONFIG1_TDMSLLN_MSK	GENMASK(8, 4)
#define TFA9874_TDM_CONFIG1_TDMBRMG_MSK	GENMASK(13, 9)
#define TFA9874_TDM_CONFIG1_TDMDEL	BIT(14)
#define TFA9874_TDM_CONFIG2		0x22
#define TFA9874_TDM_CONFIG2_TDMSSIZE_MSK GENMASK(6, 2)
#define TFA9874_TDM_CONFIG3		0x23
#define TFA9874_TDM_CONFIG3_TDMSPKE	BIT(0)
#define TFA9874_TDM_CONFIG3_TDMDCE	BIT(1)
#define TFA9874_TDM_CONFIG6		0x26
#define TFA9874_TDM_CONFIG6_TDMSPKS_MSK	GENMASK(3, 0)
#define TFA9874_KEY1_UNLOCK		0x5a6b
#define TFA9874_KEY2_PROTECTED_MSB	0xa0
#define TFA9874_KEY2			0xa1
#define TFA9874_KEY2_VALUE		0x005a
#define TFA9874_KEY2_XOR		0x005a
#define TFA9874_KEY2_READBACK		0xfb

struct tfa9874 {
	struct regmap *regmap;
	struct gpio_desc *reset_gpiod;
	unsigned int revision;
	bool initializing;
	bool ready;
};

static int tfa9874_startup(struct snd_pcm_substream *substream,
			   struct snd_soc_dai *dai)
{
	struct tfa9874 *tfa9874 = snd_soc_component_get_drvdata(dai->component);

	return READ_ONCE(tfa9874->ready) ? 0 : -EIO;
}

static int tfa9874_trigger(struct snd_pcm_substream *substream, int cmd,
			   struct snd_soc_dai *dai)
{
	struct tfa9874 *tfa9874 = snd_soc_component_get_drvdata(dai->component);

	switch (cmd) {
	case SNDRV_PCM_TRIGGER_START:
	case SNDRV_PCM_TRIGGER_RESUME:
	case SNDRV_PCM_TRIGGER_PAUSE_RELEASE:
		return READ_ONCE(tfa9874->ready) ? 0 : -EIO;
	default:
		return 0;
	}
}

/* The lmi machine driver only ever runs this link at 48 kHz. */
static int tfa9874_find_sample_rate(unsigned int rate)
{
	return rate == 48000 ? 8 : -EINVAL;
}

static int tfa9874_set_tdm_bitwidth(struct snd_soc_component *component,
					    unsigned int width, unsigned int channels)
{
	unsigned int nbck, slot_len, sample_size, bits_remaining;
	int ret;

	/* Match the fixed S16_LE/stereo DAI contract, not unused TDM modes. */
	if (width != 16 || channels != 2)
		return -EINVAL;

	nbck = 0;
	slot_len = 15;
	sample_size = 15;
	bits_remaining = 0;

	ret = snd_soc_component_update_bits(component, TFA9874_TDM_CONFIG0,
					     TFA9874_TDM_CONFIG0_TDMNBCK_MSK,
					     FIELD_PREP(TFA9874_TDM_CONFIG0_TDMNBCK_MSK, nbck));
	if (ret < 0)
		return ret;

	ret = snd_soc_component_update_bits(component, TFA9874_TDM_CONFIG1,
					     TFA9874_TDM_CONFIG1_TDMSLOTS_MSK |
					     TFA9874_TDM_CONFIG1_TDMSLLN_MSK |
					     TFA9874_TDM_CONFIG1_TDMBRMG_MSK,
					     FIELD_PREP(TFA9874_TDM_CONFIG1_TDMSLOTS_MSK, channels - 1) |
					     FIELD_PREP(TFA9874_TDM_CONFIG1_TDMSLLN_MSK, slot_len) |
					     FIELD_PREP(TFA9874_TDM_CONFIG1_TDMBRMG_MSK, bits_remaining));
	if (ret < 0)
		return ret;

	ret = snd_soc_component_update_bits(component, TFA9874_TDM_CONFIG2,
					     TFA9874_TDM_CONFIG2_TDMSSIZE_MSK,
					     FIELD_PREP(TFA9874_TDM_CONFIG2_TDMSSIZE_MSK, sample_size));
	return ret < 0 ? ret : 0;
}

static int tfa9874_set_fmt(struct snd_soc_dai *dai, unsigned int fmt)
{
	struct snd_soc_component *component = dai->component;
	struct tfa9874 *tfa9874 = snd_soc_component_get_drvdata(component);
	unsigned int clkinv, delay;
	int ret;

	switch (fmt & SND_SOC_DAIFMT_CLOCK_PROVIDER_MASK) {
	case SND_SOC_DAIFMT_CBC_CFC:
		break;
	default:
		return -EINVAL;
	}

	switch (fmt & SND_SOC_DAIFMT_INV_MASK) {
	case SND_SOC_DAIFMT_NB_NF:
		clkinv = 0;
		break;
	case SND_SOC_DAIFMT_IB_NF:
		clkinv = TFA9874_TDM_CONFIG0_TDMCLINV;
		break;
	default:
		return -EINVAL;
	}

	switch (fmt & SND_SOC_DAIFMT_FORMAT_MASK) {
	case SND_SOC_DAIFMT_I2S:
		delay = TFA9874_TDM_CONFIG1_TDMDEL;
		break;
	case SND_SOC_DAIFMT_LEFT_J:
		delay = 0;
		break;
	default:
		return -EINVAL;
	}

	/* Retry any cached write which previously failed on the I2C bus. */
	ret = regcache_sync(tfa9874->regmap);
	if (ret)
		return ret;

	ret = snd_soc_component_update_bits(component, TFA9874_TDM_CONFIG0,
					     TFA9874_TDM_CONFIG0_TDMCLINV, clkinv);
	if (ret < 0)
		goto err_dirty;

	ret = snd_soc_component_update_bits(component, TFA9874_TDM_CONFIG1,
					     TFA9874_TDM_CONFIG1_TDMDEL, delay);
	if (ret < 0)
		goto err_dirty;

	return 0;

err_dirty:
	/* regmap updates its cache before attempting the hardware write. */
	regcache_mark_dirty(tfa9874->regmap);
	return ret;
}

static int tfa9874_hw_params(struct snd_pcm_substream *substream,
				     struct snd_pcm_hw_params *params,
				     struct snd_soc_dai *dai)
{
	struct snd_soc_component *component = dai->component;
	struct tfa9874 *tfa9874 = snd_soc_component_get_drvdata(component);
	int sr, ret;

	if (!READ_ONCE(tfa9874->ready))
		return -EIO;

	if (params_width(params) != 16 || params_channels(params) != 2)
		return -EINVAL;

	sr = tfa9874_find_sample_rate(params_rate(params));
	if (sr < 0)
		return sr;

	ret = snd_soc_component_update_bits(component, TFA9874_AUDIO_CTR,
					     TFA9874_AUDIO_CTR_AUDFS_MSK,
					     FIELD_PREP(TFA9874_AUDIO_CTR_AUDFS_MSK, sr));
	if (ret < 0)
		return ret;

	return tfa9874_set_tdm_bitwidth(component, params_width(params),
					     params_channels(params));
}

static const struct snd_soc_dai_ops tfa9874_dai_ops = {
	.startup = tfa9874_startup,
	.trigger = tfa9874_trigger,
	.set_fmt = tfa9874_set_fmt,
	.hw_params = tfa9874_hw_params,
};

/*
 * The lmi machine driver fixes every backend to 48 kHz/S16_LE/2ch
 * (sm8250.c), so only advertise what the board can actually reach.
 */
#define TFA9874_FORMATS		SNDRV_PCM_FMTBIT_S16_LE

static struct snd_soc_dai_driver tfa9874_dai = {
	.name = "tfa9874-hifi",
	.playback = {
		.stream_name	= "HiFi Playback",
		.formats	= TFA9874_FORMATS,
		.rates		= SNDRV_PCM_RATE_48000,
		.rate_min	= 48000,
		.rate_max	= 48000,
		.channels_min	= 2,
		.channels_max	= 2,
	},
	.ops = &tfa9874_dai_ops,
};

static const struct snd_soc_dapm_widget tfa9874_dapm_widgets[] = {
	SND_SOC_DAPM_OUTPUT("OUT"),
	SND_SOC_DAPM_SUPPLY("POWER", TFA9874_SYS_CTRL, TFA9874_SYS_CTRL_PWDN, 1, NULL, 0),
	SND_SOC_DAPM_SUPPLY("DCA", TFA9874_SYS_CTRL, TFA9874_SYS_CTRL_DCA, 0, NULL, 0),
	SND_SOC_DAPM_SUPPLY("TDM", TFA9874_TDM_CONFIG0,
			    TFA9874_TDM_CONFIG0_TDME, 0, NULL, 0),
	SND_SOC_DAPM_OUT_DRV("AMPE", TFA9874_SYS_CTRL, TFA9874_SYS_CTRL_AMPE, 0, NULL, 0),
	SND_SOC_DAPM_AIF_IN("AIFIN", "HiFi Playback", 0, SND_SOC_NOPM, 0, 0),
};

static const struct snd_soc_dapm_route tfa9874_dapm_routes[] = {
	{ "OUT", NULL, "AMPE" },
	{ "AMPE", NULL, "POWER" },
	{ "AMPE", NULL, "DCA" },
	{ "AMPE", NULL, "TDM" },
	{ "AMPE", NULL, "AIFIN" },
};

static int tfa9874_suspend(struct snd_soc_component *component);
static int tfa9874_resume(struct snd_soc_component *component);

static const struct snd_soc_component_driver tfa9874_component = {
	.dapm_widgets		= tfa9874_dapm_widgets,
	.num_dapm_widgets	= ARRAY_SIZE(tfa9874_dapm_widgets),
	.dapm_routes		= tfa9874_dapm_routes,
	.num_dapm_routes	= ARRAY_SIZE(tfa9874_dapm_routes),
	.suspend		= tfa9874_suspend,
	.resume			= tfa9874_resume,
	.use_pmdown_time	= 1,
	.endianness		= 1,
};

static const struct reg_sequence tfa9874_init_0a74[] = {
	{ 0x02, 0x22a8 },
	{ 0x51, 0x0020 },
	{ 0x52, 0x57dc },
	{ 0x58, 0x16a4 },
	{ 0x61, 0x0110 },
	{ 0x66, 0x0701 },
	{ 0x6f, 0x00a3 },
	{ 0x70, 0x07f8 },
	{ 0x73, 0x0007 },
	{ 0x74, 0x5068 },
	{ 0x75, 0x0d28 },
	{ 0x83, 0x0594 },
	{ 0x84, 0x0001 },
	{ 0x85, 0x0001 },
	{ 0x88, 0x0000 },
	{ 0xc4, 0x2001 },
};

static const struct reg_sequence tfa9874_init_0b74[] = {
	{ 0x02, 0x22a8 },
	{ 0x51, 0x0020 },
	{ 0x52, 0x57dc },
	{ 0x58, 0x16a4 },
	{ 0x61, 0x0110 },
	{ 0x66, 0x0701 },
	{ 0x6f, 0x00a3 },
	{ 0x70, 0x07f8 },
	{ 0x73, 0x0047 },
	{ 0x74, 0x5068 },
	{ 0x75, 0x0d28 },
	{ 0x83, 0x0595 },
	{ 0x84, 0x0001 },
	{ 0x85, 0x0001 },
	{ 0x88, 0x0000 },
	{ 0xc4, 0x2001 },
};

static const struct reg_sequence tfa9874_init_0c74[] = {
	{ 0x02, 0x22c8 },
	{ 0x52, 0x57dc },
	{ 0x53, 0x003e },
	{ 0x56, 0x0400 },
	{ 0x61, 0x0110 },
	{ 0x6f, 0x00a5 },
	{ 0x70, 0x07f8 },
	{ 0x73, 0x0047 },
	{ 0x74, 0x5098 },
	{ 0x75, 0x8d28 },
	{ 0x80, 0x0000 },
	{ 0x83, 0x0799 },
	{ 0x84, 0x0081 },
};

/* Only persistent controls belong in the suspend/resume cache. */
static bool tfa9874_runtime_reg(unsigned int reg)
{
	switch (reg) {
	case TFA9874_SYS_CTRL:
	case TFA9874_SYS_CTRL1:
	case TFA9874_AUDIO_CTR:
	case TFA9874_TDM_CONFIG0:
	case TFA9874_TDM_CONFIG1:
	case TFA9874_TDM_CONFIG2:
	case TFA9874_TDM_CONFIG3:
	case TFA9874_TDM_CONFIG6:
		return true;
	default:
		return false;
	}
}

static bool tfa9874_readable_reg(struct device *dev, unsigned int reg)
{
	return tfa9874_runtime_reg(reg) || reg == TFA9874_REVISION ||
		reg == TFA9874_KEY2_READBACK;
}

static bool tfa9874_writeable_reg(struct device *dev, unsigned int reg)
{
	struct tfa9874 *tfa9874 = dev_get_drvdata(dev);

	if (tfa9874_runtime_reg(reg))
		return true;
	/* Write-only initialization words must never enter the runtime cache. */
	if (!READ_ONCE(tfa9874->initializing))
		return false;

	switch (reg) {
	case TFA9874_KEY1:
	case TFA9874_KEY2_PROTECTED_MSB:
	case TFA9874_KEY2:
	/* Revision-specific initialization registers. */
	case 0x51:
	case 0x52:
	case 0x53:
	case 0x56:
	case 0x58:
	case 0x61:
	case 0x66:
	case 0x6f:
	case 0x70:
	case 0x73:
	case 0x74:
	case 0x75:
	case 0x80:
	case 0x83:
	case 0x84:
	case 0x85:
	case 0x88:
	case 0xc4:
		return true;
	default:
		return false;
	}
}

static bool tfa9874_volatile_reg(struct device *dev, unsigned int reg)
{
	return !tfa9874_runtime_reg(reg);
}

static const struct regmap_config tfa9874_regmap = {
	.reg_bits = 8,
	.val_bits = 16,
	.max_register = 0xff,
	.readable_reg = tfa9874_readable_reg,
	.writeable_reg = tfa9874_writeable_reg,
	.volatile_reg = tfa9874_volatile_reg,
	.cache_type = REGCACHE_RBTREE,
};

static int tfa9874_init_cache(struct regmap *regmap)
{
	unsigned int reg, val;
	int ret;

	/* Bypassed initialization left no cached runtime register values. */
	for (reg = TFA9874_SYS_CTRL; reg <= TFA9874_TDM_CONFIG6; reg++) {
		if (!tfa9874_runtime_reg(reg))
			continue;
		ret = regmap_read(regmap, reg, &val);
		if (ret)
			return ret;
	}

	regcache_mark_dirty(regmap);
	return regcache_sync(regmap);
}

static int tfa9874_unlock_protected_regs(struct regmap *regmap)
{
	unsigned int val;
	int ret;

	ret = regmap_write(regmap, TFA9874_KEY1, TFA9874_KEY1_UNLOCK);
	if (ret)
		return ret;

	ret = regmap_read(regmap, TFA9874_KEY2_READBACK, &val);
	if (ret)
		return ret;

	ret = regmap_write(regmap, TFA9874_KEY2_PROTECTED_MSB,
			   (val ^ TFA9874_KEY2_XOR) & 0xffff);
	if (ret)
		return ret;

	ret = regmap_write(regmap, TFA9874_KEY1, TFA9874_KEY1_UNLOCK);
	if (ret)
		return ret;

	ret = regmap_write(regmap, TFA9874_KEY2, TFA9874_KEY2_VALUE);
	if (ret)
		return ret;

	return regmap_write(regmap, TFA9874_KEY1, 0x0000);
}

static int tfa9874_do_init_sequence(struct device *dev, struct regmap *regmap,
				  unsigned int revision)
{
	const struct reg_sequence *sequence;
	unsigned int sequence_len;
	int ret;

	switch (revision) {
	case 0x0a74:
		sequence = tfa9874_init_0a74;
		sequence_len = ARRAY_SIZE(tfa9874_init_0a74);
		break;
	case 0x0b74:
		sequence = tfa9874_init_0b74;
		sequence_len = ARRAY_SIZE(tfa9874_init_0b74);
		break;
	case 0x0c74:
		sequence = tfa9874_init_0c74;
		sequence_len = ARRAY_SIZE(tfa9874_init_0c74);
		break;
	default:
		dev_err(dev, "unsupported TFA9874 revision %#x\n", revision);
		return -ENODEV;
	}

	ret = tfa9874_unlock_protected_regs(regmap);
	if (ret)
		return ret;

	ret = regmap_multi_reg_write(regmap, sequence, sequence_len);
	if (ret)
		return ret;

	ret = regmap_update_bits(regmap, TFA9874_SYS_CTRL1,
					 TFA9874_SYS_CTRL1_MANSCONF,
					 TFA9874_SYS_CTRL1_MANSCONF);
	if (ret)
		return ret;

	ret = regmap_update_bits(regmap, TFA9874_TDM_CONFIG3,
				 TFA9874_TDM_CONFIG3_TDMSPKE |
				 TFA9874_TDM_CONFIG3_TDMDCE,
				 TFA9874_TDM_CONFIG3_TDMSPKE);
	if (ret)
		return ret;

	return regmap_update_bits(regmap, TFA9874_TDM_CONFIG6,
				  TFA9874_TDM_CONFIG6_TDMSPKS_MSK, 0);
}

static int tfa9874_write_init_sequence(struct device *dev, struct regmap *regmap,
				       unsigned int revision)
{
	struct tfa9874 *tfa9874 = dev_get_drvdata(dev);
	int ret;

	/* Unreadable registers are nonvolatile to regmap, so bypass is required. */
	regcache_cache_bypass(regmap, true);
	WRITE_ONCE(tfa9874->initializing, true);
	ret = tfa9874_do_init_sequence(dev, regmap, revision);
	WRITE_ONCE(tfa9874->initializing, false);
	regcache_cache_bypass(regmap, false);

	return ret;
}

static void tfa9874_hw_reset(struct tfa9874 *tfa9874)
{
	if (!tfa9874->reset_gpiod)
		return;

	gpiod_set_value_cansleep(tfa9874->reset_gpiod, 1);
	usleep_range(10000, 12000);
	gpiod_set_value_cansleep(tfa9874->reset_gpiod, 0);
	usleep_range(10000, 12000);
}

static void tfa9874_power_down(void *data)
{
	struct tfa9874 *tfa9874 = data;
	int ret;

	WRITE_ONCE(tfa9874->ready, false);
	/* Bypass the cache so saved DAPM state is not replaced by shutdown. */
	regcache_cache_only(tfa9874->regmap, false);
	regcache_cache_bypass(tfa9874->regmap, true);
	ret = regmap_write(tfa9874->regmap, TFA9874_SYS_CTRL,
			   BIT(TFA9874_SYS_CTRL_PWDN));
	regcache_cache_bypass(tfa9874->regmap, false);
	if (ret)
		dev_warn(regmap_get_device(tfa9874->regmap),
			 "failed to power down amplifier: %d\n", ret);
	if (tfa9874->reset_gpiod)
		gpiod_set_value_cansleep(tfa9874->reset_gpiod, 1);
	regcache_cache_only(tfa9874->regmap, true);
	regcache_mark_dirty(tfa9874->regmap);
}

static int tfa9874_suspend(struct snd_soc_component *component)
{
	struct tfa9874 *tfa9874 = snd_soc_component_get_drvdata(component);

	tfa9874_power_down(tfa9874);
	return 0;
}

static int tfa9874_resume(struct snd_soc_component *component)
{
	struct tfa9874 *tfa9874 = snd_soc_component_get_drvdata(component);
	int ret;

	/*
	 * VDD is a board-fixed rail on lmi (no vdd-supply in the DTS), so a
	 * resume only has to reset the chip and restore its register cache.
	 */
	tfa9874_hw_reset(tfa9874);
	regcache_cache_only(tfa9874->regmap, false);

	ret = tfa9874_write_init_sequence(component->dev, tfa9874->regmap,
					  tfa9874->revision);
	if (ret) {
		dev_err(component->dev, "failed to restore registers: %d\n", ret);
		goto err_power_down;
	}

	ret = regcache_sync(tfa9874->regmap);
	if (ret) {
		dev_err(component->dev, "failed to sync regcache: %d\n", ret);
		goto err_power_down;
	}

	WRITE_ONCE(tfa9874->ready, true);
	return 0;

err_power_down:
	tfa9874_power_down(tfa9874);
	return ret;
}

static int tfa9874_i2c_probe(struct i2c_client *i2c)
{
	struct device *dev = &i2c->dev;
	struct tfa9874 *tfa9874;
	unsigned int val, revision;
	int ret;

	tfa9874 = devm_kzalloc(dev, sizeof(*tfa9874), GFP_KERNEL);
	if (!tfa9874)
		return -ENOMEM;

	/* Also used by the component suspend/resume callbacks. */
	dev_set_drvdata(dev, tfa9874);

	tfa9874->reset_gpiod = devm_gpiod_get_optional(dev, "reset", GPIOD_OUT_LOW);
	if (IS_ERR(tfa9874->reset_gpiod))
		return dev_err_probe(dev, PTR_ERR(tfa9874->reset_gpiod),
				     "failed to get reset GPIO\n");

	tfa9874->regmap = devm_regmap_init_i2c(i2c, &tfa9874_regmap);
	if (IS_ERR(tfa9874->regmap))
		return PTR_ERR(tfa9874->regmap);
	/* LIFO cleanup: unregister ASoC, power down, then release the regmap. */
	ret = devm_add_action_or_reset(dev, tfa9874_power_down, tfa9874);
	if (ret)
		return ret;

	tfa9874_hw_reset(tfa9874);

	regcache_cache_bypass(tfa9874->regmap, true);

	ret = regmap_read(tfa9874->regmap, TFA9874_REVISION, &val);
	if (ret) {
		dev_err(dev, "failed to read revision number: %d\n", ret);
		goto err_bypass;
	}

	revision = val & 0xffff;
	if ((revision & TFA9874_REVISION_REV_MSK) != TFA9874_REVISION_ID) {
		dev_err(dev, "invalid revision number, expected %#x, got %#x\n",
			TFA9874_REVISION_ID,
			(unsigned int)(revision & TFA9874_REVISION_REV_MSK));
		ret = -ENODEV;
		goto err_bypass;
	}

	tfa9874->revision = revision;

	ret = regmap_write(tfa9874->regmap, TFA9874_SYS_CTRL,
			   BIT(TFA9874_SYS_CTRL_I2CR));
	if (ret) {
		dev_err(dev, "failed to reset I2C registers: %d\n", ret);
		goto err_bypass;
	}

	ret = tfa9874_write_init_sequence(dev, tfa9874->regmap, revision);
	if (ret) {
		dev_err(dev, "failed to initialize registers: %d\n", ret);
		goto err_bypass;
	}

	regcache_cache_bypass(tfa9874->regmap, false);
	ret = tfa9874_init_cache(tfa9874->regmap);
	if (ret) {
		dev_err(dev, "failed to initialize regcache: %d\n", ret);
		return ret;
	}
	WRITE_ONCE(tfa9874->ready, true);

	return devm_snd_soc_register_component(dev, &tfa9874_component,
					       &tfa9874_dai, 1);

err_bypass:
	regcache_cache_bypass(tfa9874->regmap, false);
	return ret;
}

static void tfa9874_i2c_shutdown(struct i2c_client *i2c)
{
	tfa9874_power_down(i2c_get_clientdata(i2c));
}

static const struct i2c_device_id tfa9874_i2c_id[] = {
	{ "tfa9874" },
	{ }
};
MODULE_DEVICE_TABLE(i2c, tfa9874_i2c_id);

static const struct of_device_id tfa9874_of_match[] = {
	{ .compatible = "nxp,tfa9874" },
	{ }
};
MODULE_DEVICE_TABLE(of, tfa9874_of_match);

static struct i2c_driver tfa9874_i2c_driver = {
	.driver = {
		.name = "tfa9874",
		.of_match_table = tfa9874_of_match,
	},
	.probe = tfa9874_i2c_probe,
	.shutdown = tfa9874_i2c_shutdown,
	.id_table = tfa9874_i2c_id,
};
module_i2c_driver(tfa9874_i2c_driver);

MODULE_DESCRIPTION("ASoC NXP/Goodix TFA9874 speaker amplifier driver");
MODULE_LICENSE("GPL");
