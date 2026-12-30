// SPDX-License-Identifier: GPL-2.0
/*
 * Read-only battery & AC status driver for HP Omni 10 (Bay Trail, board 2177).
 *
 * The DSDT hides PNP0C0A (BATC) and leaves ADP1 stuck online because
 * \_SB.I2C1.AVBL remains 0 (no GenericSerialBus OpRegion handler).
 * This driver reads the EC battery registers directly from I2C bus
 * 80860F41:00 (\_SB.I2C1) at 7-bit address 0x0f and registers standard
 * Linux power_supply devices: BAT0 and AC0.
 */

#include <linux/delay.h>
#include <linux/dmi.h>
#include <linux/i2c.h>
#include <linux/jiffies.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/power_supply.h>
#include <linux/string.h>

#define HP_OMNI_I2C_PARENT	"80860F41:00"
#define HP_OMNI_EC_ADDR		0x0f
#define HP_OMNI_CACHE_MS	1000
#define HP_OMNI_READ_RETRIES	5

/* DSDT \_SB.I2C1 OperationRegion (DVUM) register offsets */
#define REG_TEMP		0x04 /* BATP: 0.1 K */
#define REG_VOLT		0x05 /* BAVO: mV */
#define REG_CURR		0x06 /* BACU: signed mA */
#define REG_CURR_AVG		0x07 /* BAAC: signed mA */
#define REG_SOC			0x09 /* BARS: % (byte) */
#define REG_RM			0x0a /* BARC: mAh */
#define REG_FCC			0x0b /* BAFC: mAh */
#define REG_CC_MAX		0x0c /* BACC: mA */
#define REG_CV_MAX		0x0d /* BACV: mV */
#define REG_CYCLES		0x0f /* BACO: count */
#define REG_DC			0x10 /* BADC: mAh */
#define REG_DV			0x11 /* BADV: mV */
#define REG_ACDC		0x14 /* ACDC: byte (bit0=AC, bit4=present, bit6=charging) */
#define REG_MBAS		0x15 /* MBAS: byte (bit0=discharging, bit1=charging) */
#define REG_DEVN		0x1d /* DEVN: ASCII model string */

#define ACDC_AC_ONLINE		BIT(0)
#define ACDC_BAT_PRESENT	BIT(4)
#define MBAS_DISCHARGING	BIT(0)
#define MBAS_CHARGING		BIT(1)

struct hp_omni_bat {
	struct i2c_client *client;
	struct power_supply *bat_psy;
	struct power_supply *ac_psy;
	struct mutex lock;
	unsigned long last_update;
	bool valid;

	u16 temp_dk;
	u16 volt_mv;
	s16 curr_ma;
	s16 curr_avg_ma;
	u8 soc;
	u16 rm_mah;
	u16 fcc_mah;
	u16 cc_max_ma;
	u16 cv_max_mv;
	u16 cycles;
	u16 dc_mah;
	u16 dv_mv;
	u8 acdc;
	u8 mbas;
	char model_name[17];
};

static struct i2c_client *hp_omni_client;

static int ec_read_word(struct i2c_client *client, u8 reg, u16 *out)
{
	int i, val;

	for (i = 0; i < HP_OMNI_READ_RETRIES; i++) {
		val = i2c_smbus_read_word_data(client, reg);
		if (val >= 0) {
			*out = (u16)val;
			return 0;
		}
		usleep_range(3000, 6000);
	}
	return val;
}

static int ec_read_byte(struct i2c_client *client, u8 reg, u8 *out)
{
	int i, val;

	for (i = 0; i < HP_OMNI_READ_RETRIES; i++) {
		val = i2c_smbus_read_byte_data(client, reg);
		if (val >= 0) {
			*out = (u8)val;
			return 0;
		}
		usleep_range(3000, 6000);
	}
	return val;
}

static int hp_omni_refresh_locked(struct hp_omni_bat *d)
{
	struct i2c_client *c = d->client;
	u16 w;
	u8 b;
	int ok = 0;

	if (d->valid && time_before(jiffies, d->last_update + msecs_to_jiffies(HP_OMNI_CACHE_MS)))
		return 0;

	if (ec_read_byte(c, REG_ACDC, &b) == 0) { d->acdc = b; ok++; }
	if (ec_read_byte(c, REG_MBAS, &b) == 0) { d->mbas = b; ok++; }
	if (ec_read_byte(c, REG_SOC, &b) == 0) { d->soc = min_t(u8, b, 100); ok++; }
	if (ec_read_word(c, REG_TEMP, &w) == 0) { d->temp_dk = w; ok++; }
	if (ec_read_word(c, REG_VOLT, &w) == 0) { d->volt_mv = w; ok++; }
	if (ec_read_word(c, REG_CURR, &w) == 0) { d->curr_ma = (s16)w; ok++; }
	if (ec_read_word(c, REG_CURR_AVG, &w) == 0) { d->curr_avg_ma = (s16)w; ok++; }
	if (ec_read_word(c, REG_RM, &w) == 0) { d->rm_mah = w; ok++; }
	if (ec_read_word(c, REG_FCC, &w) == 0) { d->fcc_mah = w; ok++; }
	if (ec_read_word(c, REG_CYCLES, &w) == 0) { d->cycles = w; ok++; }

	if (!ok && !d->valid)
		return -EIO;

	d->valid = true;
	d->last_update = jiffies;
	return 0;
}

static int hp_omni_bat_status(const struct hp_omni_bat *d)
{
	bool ac_online = !!(d->acdc & ACDC_AC_ONLINE);

	if (!(d->acdc & ACDC_BAT_PRESENT))
		return POWER_SUPPLY_STATUS_UNKNOWN;
	if ((d->mbas & MBAS_CHARGING) || (ac_online && d->curr_ma > 0))
		return POWER_SUPPLY_STATUS_CHARGING;
	if ((d->mbas & MBAS_DISCHARGING) || d->curr_ma < 0)
		return POWER_SUPPLY_STATUS_DISCHARGING;
	if (ac_online && d->soc >= 99)
		return POWER_SUPPLY_STATUS_FULL;
	return ac_online ? POWER_SUPPLY_STATUS_NOT_CHARGING : POWER_SUPPLY_STATUS_DISCHARGING;
}

static int hp_omni_bat_get_prop(struct power_supply *psy,
				enum power_supply_property psp,
				union power_supply_propval *val)
{
	struct hp_omni_bat *d = power_supply_get_drvdata(psy);
	int ret;

	mutex_lock(&d->lock);
	ret = hp_omni_refresh_locked(d);
	if (ret) {
		mutex_unlock(&d->lock);
		return ret;
	}

	switch (psp) {
	case POWER_SUPPLY_PROP_STATUS:
		val->intval = hp_omni_bat_status(d);
		break;
	case POWER_SUPPLY_PROP_PRESENT:
		val->intval = !!(d->acdc & ACDC_BAT_PRESENT);
		break;
	case POWER_SUPPLY_PROP_TECHNOLOGY:
		val->intval = POWER_SUPPLY_TECHNOLOGY_LIPO;
		break;
	case POWER_SUPPLY_PROP_CAPACITY:
		val->intval = d->soc;
		break;
	case POWER_SUPPLY_PROP_VOLTAGE_NOW:
		val->intval = d->volt_mv * 1000;
		break;
	case POWER_SUPPLY_PROP_VOLTAGE_MIN_DESIGN:
		val->intval = d->dv_mv * 1000;
		break;
	case POWER_SUPPLY_PROP_CURRENT_NOW:
		val->intval = d->curr_ma * 1000;
		break;
	case POWER_SUPPLY_PROP_CURRENT_AVG:
		val->intval = d->curr_avg_ma * 1000;
		break;
	case POWER_SUPPLY_PROP_POWER_NOW:
		val->intval = abs((int)d->curr_ma) * (int)d->volt_mv;
		break;
	case POWER_SUPPLY_PROP_CHARGE_NOW:
		val->intval = d->rm_mah * 1000;
		break;
	case POWER_SUPPLY_PROP_CHARGE_FULL:
		val->intval = d->fcc_mah * 1000;
		break;
	case POWER_SUPPLY_PROP_CHARGE_FULL_DESIGN:
		val->intval = d->dc_mah * 1000;
		break;
	case POWER_SUPPLY_PROP_CYCLE_COUNT:
		val->intval = d->cycles;
		break;
	case POWER_SUPPLY_PROP_TEMP:
		val->intval = (int)d->temp_dk - 2732;
		break;
	case POWER_SUPPLY_PROP_CONSTANT_CHARGE_CURRENT_MAX:
		val->intval = d->cc_max_ma * 1000;
		break;
	case POWER_SUPPLY_PROP_CONSTANT_CHARGE_VOLTAGE_MAX:
		val->intval = d->cv_max_mv * 1000;
		break;
	case POWER_SUPPLY_PROP_MODEL_NAME:
		val->strval = d->model_name;
		break;
	case POWER_SUPPLY_PROP_MANUFACTURER:
		val->strval = "Hewlett-Packard";
		break;
	default:
		ret = -EINVAL;
		break;
	}

	mutex_unlock(&d->lock);
	return ret;
}

static int hp_omni_ac_get_prop(struct power_supply *psy,
			       enum power_supply_property psp,
			       union power_supply_propval *val)
{
	struct hp_omni_bat *d = power_supply_get_drvdata(psy);
	int ret;

	if (psp != POWER_SUPPLY_PROP_ONLINE)
		return -EINVAL;

	mutex_lock(&d->lock);
	ret = hp_omni_refresh_locked(d);
	if (!ret)
		val->intval = !!(d->acdc & ACDC_AC_ONLINE);
	mutex_unlock(&d->lock);
	return ret;
}

static enum power_supply_property hp_omni_bat_props[] = {
	POWER_SUPPLY_PROP_STATUS,
	POWER_SUPPLY_PROP_PRESENT,
	POWER_SUPPLY_PROP_TECHNOLOGY,
	POWER_SUPPLY_PROP_CAPACITY,
	POWER_SUPPLY_PROP_VOLTAGE_NOW,
	POWER_SUPPLY_PROP_VOLTAGE_MIN_DESIGN,
	POWER_SUPPLY_PROP_CURRENT_NOW,
	POWER_SUPPLY_PROP_CURRENT_AVG,
	POWER_SUPPLY_PROP_POWER_NOW,
	POWER_SUPPLY_PROP_CHARGE_NOW,
	POWER_SUPPLY_PROP_CHARGE_FULL,
	POWER_SUPPLY_PROP_CHARGE_FULL_DESIGN,
	POWER_SUPPLY_PROP_CYCLE_COUNT,
	POWER_SUPPLY_PROP_TEMP,
	POWER_SUPPLY_PROP_CONSTANT_CHARGE_CURRENT_MAX,
	POWER_SUPPLY_PROP_CONSTANT_CHARGE_VOLTAGE_MAX,
	POWER_SUPPLY_PROP_MODEL_NAME,
	POWER_SUPPLY_PROP_MANUFACTURER,
};

static enum power_supply_property hp_omni_ac_props[] = {
	POWER_SUPPLY_PROP_ONLINE,
};

static const struct power_supply_desc hp_omni_bat_desc = {
	.name		= "BAT0",
	.type		= POWER_SUPPLY_TYPE_BATTERY,
	.properties	= hp_omni_bat_props,
	.num_properties	= ARRAY_SIZE(hp_omni_bat_props),
	.get_property	= hp_omni_bat_get_prop,
};

static const struct power_supply_desc hp_omni_ac_desc = {
	.name		= "AC0",
	.type		= POWER_SUPPLY_TYPE_MAINS,
	.properties	= hp_omni_ac_props,
	.num_properties	= ARRAY_SIZE(hp_omni_ac_props),
	.get_property	= hp_omni_ac_get_prop,
};

static int hp_omni_probe(struct i2c_client *client)
{
	struct power_supply_config cfg = {};
	struct hp_omni_bat *d;
	u8 buf[16];
	int ret;

	d = devm_kzalloc(&client->dev, sizeof(*d), GFP_KERNEL);
	if (!d)
		return -ENOMEM;

	d->client = client;
	mutex_init(&d->lock);
	strscpy(d->model_name, "CD02031", sizeof(d->model_name));

	if (ec_read_word(client, REG_DC, &d->dc_mah) != 0)
		d->dc_mah = 8380;
	if (ec_read_word(client, REG_DV, &d->dv_mv) != 0)
		d->dv_mv = 3700;
	ec_read_word(client, REG_CC_MAX, &d->cc_max_ma);
	ec_read_word(client, REG_CV_MAX, &d->cv_max_mv);

	if (i2c_smbus_read_i2c_block_data(client, REG_DEVN, sizeof(buf), buf) > 0) {
		buf[sizeof(buf) - 1] = '\0';
		if (buf[0] >= 0x20 && buf[0] < 0x7f)
			strscpy(d->model_name, (char *)buf, sizeof(d->model_name));
	}

	mutex_lock(&d->lock);
	ret = hp_omni_refresh_locked(d);
	mutex_unlock(&d->lock);
	if (ret) {
		dev_err(&client->dev, "EC at 0x%02x did not respond (%d)\n",
			client->addr, ret);
		return ret;
	}

	cfg.drv_data = d;
	d->bat_psy = devm_power_supply_register(&client->dev, &hp_omni_bat_desc, &cfg);
	if (IS_ERR(d->bat_psy))
		return PTR_ERR(d->bat_psy);

	d->ac_psy = devm_power_supply_register(&client->dev, &hp_omni_ac_desc, &cfg);
	if (IS_ERR(d->ac_psy))
		return PTR_ERR(d->ac_psy);

	dev_info(&client->dev,
		 "HP Omni 10 EC battery ready (model=%s, %u%%, %u mV, %d mA)\n",
		 d->model_name, d->soc, d->volt_mv, d->curr_ma);
	return 0;
}

static const struct i2c_device_id hp_omni_id[] = {
	{ "hp_omni_battery", 0 },
	{ }
};
MODULE_DEVICE_TABLE(i2c, hp_omni_id);

static struct i2c_driver hp_omni_driver = {
	.driver = {
		.name = "hp_omni_battery",
	},
	.probe = hp_omni_probe,
	.id_table = hp_omni_id,
};

static const struct dmi_system_id hp_omni_dmi[] __initconst = {
	{
		.matches = {
			DMI_MATCH(DMI_PRODUCT_NAME, "HP Omni10"),
			DMI_MATCH(DMI_BOARD_NAME, "2177"),
		},
	},
	{ }
};

static struct i2c_adapter *__init find_i2c1_adapter(void)
{
	int nr;

	for (nr = 0; nr < 16; nr++) {
		struct i2c_adapter *adap = i2c_get_adapter(nr);

		if (!adap)
			continue;
		if (adap->dev.parent &&
		    strcmp(dev_name(adap->dev.parent), HP_OMNI_I2C_PARENT) == 0)
			return adap;
		i2c_put_adapter(adap);
	}
	return NULL;
}

static int __init hp_omni_init(void)
{
	struct i2c_board_info info = {
		I2C_BOARD_INFO("hp_omni_battery", HP_OMNI_EC_ADDR),
	};
	struct i2c_adapter *adap;
	int ret;

	if (!dmi_check_system(hp_omni_dmi))
		return -ENODEV;

	adap = find_i2c1_adapter();
	if (!adap) {
		pr_err("hp_omni_battery: %s adapter not found\n", HP_OMNI_I2C_PARENT);
		return -ENODEV;
	}

	ret = i2c_add_driver(&hp_omni_driver);
	if (ret) {
		i2c_put_adapter(adap);
		return ret;
	}

	hp_omni_client = i2c_new_client_device(adap, &info);
	i2c_put_adapter(adap);
	if (IS_ERR(hp_omni_client)) {
		ret = PTR_ERR(hp_omni_client);
		hp_omni_client = NULL;
		i2c_del_driver(&hp_omni_driver);
		return ret;
	}

	return 0;
}

static void __exit hp_omni_exit(void)
{
	if (hp_omni_client)
		i2c_unregister_device(hp_omni_client);
	i2c_del_driver(&hp_omni_driver);
}

module_init(hp_omni_init);
module_exit(hp_omni_exit);

MODULE_LICENSE("GPL");
MODULE_AUTHOR("NemoHeadUnit-Wireless");
MODULE_DESCRIPTION("HP Omni 10 EC read-only battery and AC power_supply driver");
