"""Offline visual fixture for Flex tool, module and labware motion."""

requirements = {"robotType": "Flex", "apiLevel": "2.25"}
metadata = {"protocolName": "Flex model inspection"}


def run(ctx):
    trash = ctx.load_trash_bin("A3")
    cycler = ctx.load_module("thermocycler module gen2")
    shaker = ctx.load_module("heaterShakerModuleV1", "D1")
    shaker.load_adapter("opentrons_96_pcr_adapter")
    tips = ctx.load_labware("opentrons_flex_96_tiprack_200ul", "C2")
    plate = ctx.load_labware("nest_96_wellplate_100ul_pcr_full_skirt", "B2")
    pipette = ctx.load_instrument("flex_1channel_1000", "left", tip_racks=[tips])
    cycler.open_lid()
    pipette.pick_up_tip()
    pipette.drop_tip(trash)
    ctx.move_labware(plate, cycler, use_gripper=True)
    ctx.home()
    cycler.close_lid()
