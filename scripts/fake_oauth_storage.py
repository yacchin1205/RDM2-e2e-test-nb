async def authorize(page, connect_link, account, transition_timeout):
    """Complete the OAuth popup on FakeOAuthStorage by choosing the given account."""
    async with page.expect_popup() as popup_info:
        await connect_link.click()
    popup = await popup_info.value
    await popup.locator(f'//button[@name = "account" and @value = "{account}"]').click()
    await popup.wait_for_event('close', timeout=transition_timeout)
