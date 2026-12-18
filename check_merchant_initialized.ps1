# Uses the existing NSSM stdout file. No NSSM configuration changes.
# Search all existing startup messages, with no 100-line limit:
Select-String -Path 'C:\inetpub\logs\merchant_output.txt' -SimpleMatch '[MERCHANT DEBUG]'

# Then watch new stdout messages:
Get-Content -Path 'C:\inetpub\logs\merchant_output.txt' -Tail 0 -Wait | Select-String -SimpleMatch '[MERCHANT DEBUG]'
