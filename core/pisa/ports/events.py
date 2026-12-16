"""What the brain's event tools and the Ticketmaster connector share: the error a search raises."""


class TicketmasterError(Exception):
    """A call failed (`status`: the HTTP status, None when nothing answered or no key is set up)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
