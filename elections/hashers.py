from django.contrib.auth.hashers import PBKDF2PasswordHasher


class VoterPasswordHasher(PBKDF2PasswordHasher):
    """Fast PBKDF2 for committee-issued voter passwords, so a whole spreadsheet hashes inside one web request.

    Those passwords are short and printed on the committee's sheet; a slow hash would not protect them.
    Committee accounts keep the default hasher.
    """

    algorithm = "pbkdf2_voter"
    iterations = 2000
