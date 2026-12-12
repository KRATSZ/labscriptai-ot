"""Offline Flex inspection with raised shelves, a movable plate and no liquids."""

requirements = {"robotType": "Flex", "apiLevel": "2.25"}
metadata = {"protocolName": "Flex staging inspection"}


def run(ctx):
    ctx.load_module("temperatureModuleV2", "D1").load_adapter("opentrons_96_well_aluminum_block")
    ctx.load_module("magneticBlockV1", "C3")
    ctx.load_labware("nest_12_reservoir_15ml", "C2")
    ctx.load_labware("opentrons_flex_96_tiprack_50ul", "B1")
    ctx.load_labware("opentrons_flex_96_filtertiprack_1000ul", "B3")
    ctx.load_instrument("flex_8channel_1000", "left")
    ctx.load_instrument("flex_1channel_50", "right")
    plate = ctx.load_labware("nest_96_wellplate_100ul_pcr_full_skirt", "C4")
    ctx.move_labware(plate, "B2", use_gripper=True)
    ctx.move_labware(plate, "D4", use_gripper=True)
